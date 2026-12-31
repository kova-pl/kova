#include "rt_resource_internal.h"
#include "kova/runtime/rt_internal.h"
#undef NDEBUG
#include <assert.h>
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern kova_task_sched_sidecar_t *kova_slot_bind(kova_resource_group_t *,
                                                 void **, uint16_t);
extern bool kova_slot_unbind(void **, uint64_t);
extern bool kova_rg_limit(kova_resource_group_t *, unsigned, uint64_t);
extern kova_resource_txn_t *kova_txn_new(kova_resource_group_t *,
                                         const kova_resource_request_t *);
extern kova_resource_ticket_t *kova_txn_ticket(kova_resource_txn_t *, unsigned);
extern void kova_txn_end(kova_resource_txn_t *);
extern kova_pressure_t kova_rg_pressure(kova_resource_group_t *);
typedef struct {
  void *arg, *result;
  bool settle;
} race_t;
static void compete(void *arg) {
  race_t *r = arg;
  kova_resource_request_t req = {.amount = {[KOVA_RES_LIVE_TASK] = 1}};
  r->result = r->settle ? (kova_resource_settle(r->arg, 1) ? r->arg : NULL)
                        : kova_txn_new(r->arg, &req);
}
static void *race(void *arg, bool settle) {
  race_t x = {.arg = arg, .settle = settle}, y = x;
  keel_os_thread_t a, b;
  assert(keel_os_thread_start(&a, compete, &x));
  assert(keel_os_thread_start(&b, compete, &y));
  keel_os_thread_join(a);
  keel_os_thread_join(b);
  assert(!!x.result != !!y.result);
  return x.result ? x.result : y.result;
}

// A zero hard limit is accepted iff both provisional and live usage are zero.
static void assert_empty(kova_resource_group_t *g) {
  for (; g; g = g->parent) {
    for (unsigned i = 0; i <= KOVA_RES_COUNT; i++) {
      assert(kova_rg_limit(g, i, 0));
      assert(kova_rg_limit(g, i, i == KOVA_RES_LIVE_TASK ? 1 : UINT64_MAX));
    }
  }
}
extern bool kova_rg_install(uint64_t, uint64_t, uint64_t, int64_t, int64_t,
                            bool (*)(int64_t, int64_t),
                            void (*)(int64_t, int64_t),
                            void (*)(int64_t, int64_t));
static int charges, refunds;
static bool charge(int64_t ctrl, int64_t bytes) {
  assert(ctrl == 42 && bytes == 32);
  return ++charges > 1;
}
static void refund(int64_t ctrl, int64_t bytes) {
  assert(ctrl == 42 && bytes == 32);
  refunds++;
}
static void retire(int64_t ctrl, int64_t backing) {
  assert(ctrl == 42 && backing == 7);
}
static bool install(kova_resource_group_t *g) {
  return kova_rg_install(g->id, g->generation, INT64_MAX, 42, 7, charge,
                         refund, retire);
}
static void try_install(void *arg) { assert(!install(arg)); }
static void test_adapter(kova_resource_group_t *g) {
  kova_resource_group_t *root = g;
  while (root->parent)
    root = root->parent;
  assert(install(root));
  // Each retry needs the entire capacity at every depth. A leaked provisional
  // unit in any dimension after a rejected callback must fail the next retry.
  for (kova_resource_group_t *p = g; p; p = p->parent) {
    for (unsigned i = 0; i < KOVA_RES_COUNT; i++)
      assert(kova_rg_limit(p, i, 1));
    assert(kova_rg_limit(p, KOVA_RES_COUNT, 32));
  }
  kova_resource_request_t r = {.physical_bytes = 32};
  for (unsigned i = 0; i < KOVA_RES_COUNT; ++i)
    r.amount[i] = 1;
  assert(!kova_txn_new(g, &r));
  assert(charges == 1 && !refunds);
  kova_resource_txn_t *t = kova_txn_new(g, &r);
  assert(t);
  kova_resource_rollback(t);
  kova_txn_end(t);
  assert(charges == 2 && refunds == 1);
  t = kova_txn_new(g, &r);
  assert(t);
  kova_resource_commit(t);
  kova_txn_end(t);
  assert(charges == 3 && refunds == 2);
  for (; g; g = g->parent)
    for (unsigned i = 0; i <= KOVA_RES_COUNT; i++)
      assert(kova_rg_limit(g, i, 0));
}
static void test_ledger(kova_resource_group_t *g) {
  assert(kova_rg_limit(g->parent, KOVA_RES_LIVE_TASK, 1));
  assert(kova_rg_limit(g, KOVA_RES_TIMER, 0));
  kova_resource_request_t req = {.physical_bytes = 32};
  for (int i = 0; i < KOVA_RES_COUNT; i++)
    req.amount[i] = 1;
  assert(!kova_txn_new(g, &req));
  assert_empty(g);
  kova_resource_txn_t *t = race(g, false);
  kova_resource_commit(t);
  assert(kova_rg_pressure(g) == KOVA_PRESSURE_HARD);
  kova_resource_ticket_t *q = kova_txn_ticket(t, KOVA_RES_LIVE_TASK);
  assert(race(q, true) == q);
  kova_txn_end(t);
  assert(kova_rg_pressure(g) == KOVA_PRESSURE_NORMAL);
  t = kova_txn_new(g, &req);
  assert(t);
  kova_resource_group_t *root = g;
  while (root->parent)
    root = root->parent;
  keel_os_thread_t worker;
  assert(keel_os_thread_start(&worker, try_install, root));
  kova_resource_rollback(t);
  keel_os_thread_join(worker);
  kova_txn_end(t);
  assert(!install(root) && !charges && !refunds);
  assert_empty(g);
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
  h[0] = h[8];
  for (unsigned i = 1; i < 8; i++)
    assert(!kova_rg_create(h, h[i - 1].id, h[i - 1].generation, &c, &h[i]));
  g = kova_rg_get(h[7].id, h[7].generation);
  test_adapter(g);
  kova_rg_put(g->id, g->generation);
  for (unsigned i = 0; i < 8; i++)
    kova_rg_release(h[i].id, h[i].generation);
}
