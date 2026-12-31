#include "rt_resource_internal.h"
#include <stdlib.h>

extern void *kova_page_new(kova_resource_group_t *, size_t);
extern void **kova_rg_pages(kova_resource_group_t *);
extern void kova_rg_lock(void);
extern void kova_rg_unlock(void);
extern bool kova_rg_open_locked(kova_resource_group_t *);
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_worker_group_state_t *kova_rg_worker(kova_resource_group_t *,
                                                 uint32_t);

struct kova_task_slot {
  kova_task_sched_sidecar_t hot;
  kova_task_slot_meta_t meta;
};
uint32_t kova_slot_index(kova_task_sched_sidecar_t *hot) {
  return ((kova_task_slot_t *)hot)->meta.slot_index;
}
typedef struct page {
  struct page *next;
  uint32_t index, head;
  kova_task_slot_t slots[KOVA_TASK_SLOTS_PER_PAGE];
} page_t;
void kova_slots_destroy(void *pages) {
  page_t *p = pages;
  while (p) {
    page_t *next = p->next;
    free(p);
    p = next;
  }
}

// The caller supplies the live task's slab_next word before publication.
kova_task_sched_sidecar_t *kova_slot_bind(kova_resource_group_t *g, void **word,
                                          uint16_t worker) {
  if (!word || *word || !kova_rg_worker(g, worker))
    return NULL;
  void **pages = kova_rg_pages(g);
  kova_rg_lock();
  if (!kova_rg_open_locked(g))
    goto fail;
  page_t *first = *pages, *p = first;
  while (p && p->head == KOVA_TASK_SLOTS_PER_PAGE)
    p = p->next;
  if (!p) {
    if (first && first->index == (UINT32_MAX >> 10))
      goto fail;
    kova_rg_unlock();
    p = kova_page_new(g, sizeof(*p));
    if (!p)
      return NULL;
    kova_rg_lock();
    first = *pages;
    p->index = first ? first->index + 1 : 0;
    p->next = first;
    for (uint32_t i = 0; i < KOVA_TASK_SLOTS_PER_PAGE; i++) {
      p->slots[i].meta.slot_index = (p->index << 10) | i;
      p->slots[i].meta.next_free = i + 1;
    }
    *pages = p;
    if (!kova_rg_open_locked(g))
      goto fail;
  }
  kova_task_slot_t *slot = &p->slots[p->head];
  p->head = slot->meta.next_free;
  atomic_fetch_add(&g->refs, 1);
  atomic_store(&slot->meta.refs, 1);
  slot->hot =
      (kova_task_sched_sidecar_t){.group = g,
                                  .slot_generation = ++slot->meta.incarnation,
                                  .home_worker = worker,
                                  .last_worker = KOVA_WORKER_INVALID};
  *word = slot;
  kova_rg_unlock();
  return &slot->hot;
fail:
  kova_rg_unlock();
  return NULL;
}

bool kova_slot_unbind(void **word, uint64_t generation) {
  kova_rg_lock();
  kova_task_slot_t *s = *word;
  if (!s || s->hot.slot_generation != generation || s->meta.refs != 1 ||
      s->meta.delivery_refs || (s->hot.flags & KOVA_QUEUE_OWNER_MASK)) {
    kova_rg_unlock();
    return false;
  }
  kova_resource_group_t *g = s->hot.group;
  *word = NULL;
  uint32_t i = s->meta.slot_index & 1023;
  page_t *p = (page_t *)((char *)(s - i) - offsetof(page_t, slots));
  s->hot = (kova_task_sched_sidecar_t){0};
  s->meta = (kova_task_slot_meta_t){.incarnation = generation,
                                    .slot_index = s->meta.slot_index,
                                    .next_free = p->head};
  if (generation != UINT64_MAX)
    p->head = i;
  kova_rg_unlock();
  kova_rg_put(g->id, g->generation);
  return true;
}
