#include "rt_resource_internal.h"
#undef NDEBUG
#include <assert.h>
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern kova_task_sched_sidecar_t *kova_slot_bind(kova_resource_group_t *,
                                                 void **, uint16_t);
extern bool kova_slot_unbind(void **, uint64_t);
int main(void) {
  kova_resource_group_config_t c = {
      .weight = 1024, .max_parallelism = 2, .cleanup_bps = 625};
  kova_resource_group_handle_t h[9];
  uint64_t id = 0, gen = 0;
  for (int i = 0; i < 8; i++) {
    assert(!kova_rg_create(h, id, gen, &c, &h[i]));
    id = h[i].id;
    gen = h[i].generation;
  }
  assert(kova_rg_create(h, id, gen, &c, &h[8]));
  kova_resource_group_t *g = kova_rg_get(id, gen);
  void *words[1025] = {0};
  for (int i = 0; i < 1025; i++)
    assert(kova_slot_bind(g, &words[i], 1)->slot_generation == 1);
  assert(kova_slot_unbind(words + 1024, 1));
  assert(kova_slot_bind(g, words + 1024, 0)->slot_generation == 2);
  assert(!kova_slot_unbind(words + 1024, 1));
  assert(!kova_rg_close(h[0].id, h[0].generation));
  for (int i = 0; i < 8; i++)
    kova_rg_release(h[i].id, h[i].generation);
  for (int i = 0; i < 1025; i++)
    assert(kova_slot_unbind(words + i, i == 1024 ? 2 : 1));
  assert(!kova_slot_bind(g, words, 0));
  kova_rg_release(id, gen);
  assert(!kova_rg_create(h, 0, 0, &c, &h[8]));
  assert(h[8].id == h[0].id && !kova_rg_retain(h[0].id, h[0].generation));
  kova_rg_release(h[8].id, h[8].generation);
}
