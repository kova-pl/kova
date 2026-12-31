#include "rt_resource_internal.h"
#include "kova/runtime/rt_internal.h"
#undef NDEBUG
#include <assert.h>
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern struct kova_resource_owner *kova_rg_owner(kova_resource_group_t *);
extern void kova_reclaim_drain(void);
extern uint64_t kova_reclaim_oversized(void);
#ifdef KOVA_RT_TEST_HOOKS
extern void kova_reclaim_pause(bool);
#endif
int main(void) {
  kova_resource_group_config_t c = {.weight = 1, .max_parallelism = 2};
  kova_resource_group_handle_t h;
  assert(!kova_rg_create(&h, 0, 0, &c, &h));
  kova_resource_group_t *g = kova_rg_get(h.id, h.generation);
  struct kova_resource_owner *o = kova_rg_owner(g);
  keel_async_slab_t s;
  keel_async_slab_init(&s, 0);
  for (size_t n = 512; n <= 1048576; n *= 2)
    assert(kova_owned_slab_alloc(&s, n, o));
  assert(!kova_rg_close(h.id, h.generation));
#ifdef KOVA_RT_TEST_HOOKS
  kova_reclaim_pause(true);
#endif
  kova_owned_slab_destroy(&s, o);
  assert(!s.current && !s.live);
  keel_async_slab_destroy(&s);
  kova_resource_group_snapshot_t snap;
  assert(kova_rg_snapshot(h.id, h.generation, &snap) && !snap.frame_bytes_live);
  kova_rg_put(h.id, h.generation);
  kova_rg_release(h.id, h.generation);
#ifdef KOVA_RT_TEST_HOOKS
  assert(snap.pending_reclaim > 0 &&
         snap.physical_committed == snap.pending_reclaim);
  assert(kova_rg_snapshot(h.id, h.generation, &snap));
  kova_reclaim_pause(false);
  uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
  while (kova_rg_snapshot(h.id, h.generation, &snap)) {
    assert(snap.pending_reclaim == snap.physical_committed);
    assert(!snap.frame_bytes_live && !snap.retained_cache);
    assert(keel_monotonic_now_ns() < deadline);
    keel_wait_spin_yield();
  }
#endif
  kova_reclaim_drain();
  assert(kova_reclaim_oversized() == 3);
  assert(!kova_rg_snapshot(h.id, h.generation, &snap));
}
