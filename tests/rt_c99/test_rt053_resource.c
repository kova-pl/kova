#include "rt_resource_internal.h"
#undef NDEBUG
#include <assert.h>
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern kova_task_sched_sidecar_t *kova_slot_bind(kova_resource_group_t *,
                                                 void **, uint16_t);
extern bool kova_slot_unbind(void **, uint64_t);
#include <pthread.h>
#include <stdlib.h>
extern bool kova_rg_limit(kova_resource_group_t *, unsigned, uint64_t);
extern kova_resource_txn_t *kova_txn_new(kova_resource_group_t *,
                                         const kova_resource_request_t *);
extern kova_resource_ticket_t *kova_txn_ticket(kova_resource_txn_t *, unsigned);
extern void kova_txn_end(kova_resource_txn_t *);
extern kova_pressure_t kova_rg_pressure(kova_resource_group_t *);
static void *admit(void *arg) {
  kova_resource_request_t req = {.amount = {[KOVA_RES_LIVE_TASK] = 1}};
  return kova_txn_new(arg, &req);
}
static void *settle(void *q) { return kova_resource_settle(q, 1) ? q : NULL; }
static void test_ledger(kova_resource_group_t *g) {
  assert(kova_rg_limit(g->parent, KOVA_RES_LIVE_TASK, 1));
  assert(kova_rg_limit(g, KOVA_RES_TIMER, 0));
  kova_resource_request_t req = {
      .amount = {[KOVA_RES_LIVE_TASK] = 1, [KOVA_RES_TIMER] = 1}};
  assert(!kova_txn_new(g, &req));
  pthread_t a, b;
  void *x, *y;
  assert(!pthread_create(&a, NULL, admit, g));
  assert(!pthread_create(&b, NULL, admit, g));
  assert(!pthread_join(a, &x) && !pthread_join(b, &y));
  assert(!!x != !!y);
  kova_resource_txn_t *t = x ? x : y;
  kova_resource_commit(t);
  assert(kova_rg_pressure(g) == KOVA_PRESSURE_HARD);
  kova_resource_ticket_t *q = kova_txn_ticket(t, KOVA_RES_LIVE_TASK);
  assert(!pthread_create(&a, NULL, settle, q));
  assert(!pthread_create(&b, NULL, settle, q));
  assert(!pthread_join(a, &x) && !pthread_join(b, &y));
  assert(!!x != !!y);
  kova_txn_end(t);
  assert(kova_rg_pressure(g) == KOVA_PRESSURE_NORMAL);
  assert(kova_rg_limit(g, KOVA_RES_TIMER, 1));
  for (int i = 0; i < KOVA_RES_COUNT; i++)
    req.amount[i] = 1;
  req.physical_bytes = 32;
  t = kova_txn_new(g, &req);
  assert(t);
  kova_resource_rollback(t);
  kova_txn_end(t);
  t = kova_txn_new(g, &req);
  assert(t);
  kova_resource_commit(t);
  kova_txn_end(t);
}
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
  // A duplicate public release must not steal the child's parent pin.
  kova_rg_release(h[0].id, h[0].generation);
  kova_rg_release(h[0].id, h[0].generation);
  kova_resource_group_snapshot_t snap;
  assert(kova_rg_snapshot(h[0].id, h[0].generation, &snap));
  test_ledger(g);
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
  kova_rg_put(id, gen);
  assert(!kova_rg_snapshot(h[0].id, h[0].generation, &snap));
  assert(!kova_rg_create(h, 0, 0, &c, &h[8]));
  assert(h[8].id == h[0].id && !kova_rg_retain(h[0].id, h[0].generation));
  kova_rg_release(h[8].id, h[8].generation);
}
