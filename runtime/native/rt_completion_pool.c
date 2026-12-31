#include "rt_completion.h"
#include "kova/runtime/rt_io.h"

#include <stdlib.h>
#include <string.h>

enum { PAGE_RECORDS = 256, CACHE_RECORDS = 32, POOLED = 1, RESERVE = 2 };
typedef struct completion_page {
    struct completion_page *next;
    kova_completion_pool_t *pool;
    kova_io_completion_t records[PAGE_RECORDS];
} completion_page_t;

typedef struct {
    _Atomic(uintptr_t) returned;
    uintptr_t pending;
    kova_io_completion_t *local[CACHE_RECORDS];
    unsigned count;
} free_list_t;

struct kova_completion_pool {
    _Atomic size_t refs;
    uint16_t worker;
    completion_page_t *pages;
    free_list_t lists[2];
};

static bool grow(kova_completion_pool_t *p, bool reserve) {
#ifdef _WIN32
    completion_page_t *page = _aligned_malloc(sizeof(*page), 64);
#else
    completion_page_t *page = aligned_alloc(64, sizeof(*page));
#endif
    if (!page) return false;
    page->pool = p;
    page->next = p->pages;
    p->pages = page;
    free_list_t *list = &p->lists[reserve];
    for (unsigned i = 0; i < PAGE_RECORDS; ++i) {
        kova_io_completion_t *c = &page->records[i];
        c->pool_index = i;
        c->pool_generation = 0;
        atomic_init(&c->next, list->pending);
        list->pending = (uintptr_t)c;
    }
    return true;
}

void kova_completion_pool_destroy(kova_completion_pool_t *p) {
    if (!p || atomic_fetch_sub_explicit(&p->refs, 1, memory_order_acq_rel) != 1) return;
    while (p->pages) {
        completion_page_t *page = p->pages;
        p->pages = page->next;
#ifdef _WIN32
        _aligned_free(page);
#else
        free(page);
#endif
    }
    free(p);
}

kova_completion_pool_t *kova_completion_pool_create(uint16_t worker, uint32_t lanes) {
    kova_completion_pool_t *p = calloc(1, sizeof(*p));
    if (!p) return NULL;
    atomic_init(&p->refs, 1);
    atomic_init(&p->lists[0].returned, 0);
    atomic_init(&p->lists[1].returned, 0);
    p->worker = worker;
    for (uint64_t i = 0; i < (uint64_t)lanes * 2; i += PAGE_RECORDS) {
        if (!grow(p, true)) {
            kova_completion_pool_destroy(p);
            return NULL;
        }
    }
    return p;
}

kova_io_completion_t *kova_completion_alloc(kova_completion_pool_t *p, uint64_t slot,
                                             uint64_t wait, bool reserve) {
    if (!p || !slot || !wait || wait >> 48) return NULL;
    free_list_t *list = &p->lists[reserve];
    if (!list->count) {
        if (!list->pending)
            list->pending = atomic_exchange_explicit(&list->returned, 0, memory_order_acquire);
        if (!list->pending && (reserve || !grow(p, false))) return NULL;
        while (list->pending && list->count < CACHE_RECORDS) {
            kova_io_completion_t *c = (void *)list->pending;
            list->pending = atomic_load_explicit(&c->next, memory_order_relaxed);
            list->local[list->count++] = c;
        }
    }
    kova_io_completion_t *c = list->local[--list->count];
    uint32_t index = c->pool_index;
    uint64_t gen = c->pool_generation + 1;
    if (!gen) return NULL; /* permanently remove exhausted slot */
    atomic_fetch_add_explicit(&p->refs, 1, memory_order_relaxed);
    memset(c, 0, sizeof(*c));
    atomic_init(&c->refs, 1);
    atomic_init(&c->phase, KOVA_IO_REGISTERED);
    atomic_init(&c->task, 0);
    atomic_init(&c->bindings, 0);
    atomic_init(&c->next, 0);
    c->flags = POOLED | (reserve ? RESERVE : 0);
    c->pool_index = index;
    c->pool_generation = gen;
    c->slot_generation = slot;
    c->wait_generation = wait;
    c->home_worker = p->worker;
    return c;
}

void kova_completion_retire(kova_io_completion_t *c) {
    if (atomic_load_explicit(&c->refs, memory_order_acquire)) abort();
    kova_completion_detach(c);
    if (atomic_load_explicit(&c->phase, memory_order_acquire) == KOVA_IO_REGISTERED)
        publish_completion(c, c->slot_generation, c->wait_generation, KEEL_IO_CANCELED, 0,
                           KOVA_COMPLETION_CANCEL);
    atomic_store_explicit(&c->phase, KOVA_IO_RETIRED, memory_order_release);
    if (!(c->flags & POOLED)) return; /* caller-owned storage */
    completion_page_t *page = (void *)((char *)(c - c->pool_index) -
                                        offsetof(completion_page_t, records));
    kova_completion_pool_t *p = page->pool;
    free_list_t *list = &p->lists[(c->flags & RESERVE) != 0];
    uintptr_t head = atomic_load_explicit(&list->returned, memory_order_relaxed);
    do {
        atomic_store_explicit(&c->next, head, memory_order_relaxed);
    } while (!atomic_compare_exchange_weak_explicit(&list->returned, &head, (uintptr_t)c,
                                                    memory_order_release, memory_order_relaxed));
    kova_completion_pool_destroy(p);
}
