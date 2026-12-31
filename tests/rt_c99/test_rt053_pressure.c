#include "kova/runtime/rt_wasm.h"
#include "rt_resource_internal.h"
#include "rt_stackless_internal.h"
#undef NDEBUG
#include <assert.h>
extern bool kova_rg_bind_current(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern struct kova_resource_owner *kova_rg_owner(kova_resource_group_t *);
extern bool kova_rg_limit(kova_resource_group_t *, unsigned, uint64_t);
extern kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *);

extern void *kova_heap_frame_alloc(kova_resource_group_t *, size_t,
                                   kova_resource_txn_t **);
extern void kova_heap_frame_free(void *, kova_resource_txn_t *);
int main(void) {
  kova_resource_group_config_t c = {.weight = 1, .max_parallelism = 1};
  kova_resource_group_handle_t a, b;
  assert(!kova_rg_create(&a, 0, 0, &c, &a));
  assert(!kova_rg_create(&b, 0, 0, &c, &b));
  kova_resource_group_t *g = kova_rg_get(b.id, b.generation);
  keel_async_slab_t slab;
  keel_async_slab_init(&slab, 0);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, 8));
  assert(!kova_owned_slab_alloc(&slab, 16, kova_rg_owner(g)));
  assert(!slab.current && !kova_rg_frames(g)->frame_live);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, UINT64_MAX));
  for (int i = 0; i < 3; i++)
    assert(kova_owned_slab_alloc(&slab, 4096, kova_rg_owner(g)));
  kova_resource_group_snapshot_t s;
  assert(kova_rg_snapshot(b.id, b.generation, &s));
  assert(s.frame_bytes_live == 12288 &&
         s.physical_committed == kova_rg_frames(g)->chunk_committed);
  uint64_t physical = s.physical_committed;
  kova_resource_txn_t *ticket = NULL;
  void *heap = kova_heap_frame_alloc(g, 17, &ticket);
  assert(heap && kova_rg_frames(g)->heap_live == 32);
  assert(kova_rg_snapshot(b.id, b.generation, &s) &&
         s.frame_bytes_live == 12320 && s.physical_committed == physical + 32);
  kova_heap_frame_free(heap, ticket);
  assert(!kova_rg_frames(g)->heap_live);
  union task {
    keel_task_ctx_t ctx;
    unsigned char data[KEEL_TASK_CTX_PAYLOAD_BYTES + 192];
  } tasks[10] = {0};
  void *frames[10];
  for (int i = 0; i < 10; i++) {
    keel_task_ctx_t *ctx = &tasks[i].ctx;
    ctx->inline_frame_enabled = 1;
    keel_sl_swap_ctx(ctx);
    assert(kova_rg_bind_current(a.id, a.generation));
    frames[i] = keel_async_frame_alloc(127);
    assert(frames[i] == tasks[i].data + KEEL_TASK_CTX_PAYLOAD_BYTES);
  }
  assert(kova_rg_snapshot(a.id, a.generation, &s) &&
         s.frame_bytes_live == 1280);
  for (int i = 0; i < 10; i++) {
    keel_sl_swap_ctx(&tasks[i].ctx);
    keel_async_frame_free(frames[i], 127);
    keel_async_slab_destroy(&tasks[i].ctx.arena);
  }
  keel_sl_swap_ctx(NULL);
  assert(kova_rg_snapshot(a.id, a.generation, &s) && !s.frame_bytes_live);
  kova_rg_release(a.id, a.generation);
  assert(kova_rg_snapshot(b.id, b.generation, &s) &&
         s.frame_bytes_live == 12288 && s.physical_committed == physical);
  keel_async_slab_destroy(&slab);
  keel_async_slab_destroy(&slab);
  assert(kova_rg_snapshot(b.id, b.generation, &s) && !s.frame_bytes_live &&
         !s.physical_committed);
  kova_rg_release(b.id, b.generation);
  kova_rg_release(b.id, b.generation);
}
