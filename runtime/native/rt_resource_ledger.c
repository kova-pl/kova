#include "rt_resource_internal.h"
#include "task_envelope.h"
#include <string.h>

extern void kova_rg_lock(void);
extern void kova_rg_unlock(void);
extern bool kova_rg_open_locked(kova_resource_group_t *);
enum { PHYSICAL = KOVA_RES_COUNT, CELLS = PHYSICAL + 1 };
struct kova_resource_ledger {
  kova_resource_cell_t cells[CELLS];
  kova_pressure_t pressure;
};
struct kova_resource_txn {
  kova_resource_ticket_t tickets[CELLS];
};
extern kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *);
static void sync_frames(kova_resource_group_t *g, unsigned kind) {
  if (kind != KOVA_RES_FRAME_BYTES && kind != KOVA_RES_HEAP_FALLBACK)
    return;
  kova_frame_counters_t *f = kova_rg_frames(g);
  kova_resource_cell_t *c = g->ledger->cells;
  f->heap_live = c[KOVA_RES_HEAP_FALLBACK].logical_live;
  f->frame_live = c[KOVA_RES_FRAME_BYTES].logical_live;
  f->frame_peak = c[KOVA_RES_FRAME_BYTES].peak;
}
static uint64_t serial;

kova_resource_ledger_t *kova_ledger_new(uint32_t parallelism, bool root) {
  kova_resource_ledger_t *l = keel_task_aligned_alloc(sizeof(*l));
  if (l) {
    memset(l, 0, sizeof(*l));
    for (int i = 0; i < CELLS; i++)
      l->cells[i].hard_limit = l->cells[i].soft_limit = UINT64_MAX;
    uint64_t slots =
        root ? 2ull * parallelism : ((uint64_t)parallelism + 1) / 2;
    uint64_t floor = root ? 32 : 2;
    l->cells[KOVA_RES_CLEANUP].hard_limit = slots < floor ? floor : slots;
  }
  return l;
}
static bool fits(kova_resource_cell_t *c, uint64_t n) {
  return n <= c->hard_limit - c->reserved - c->logical_live;
}
bool kova_rg_limit(kova_resource_group_t *g, unsigned kind, uint64_t hard) {
  if (kind >= CELLS)
    return false;
  kova_rg_lock();
  kova_resource_cell_t *c = &g->ledger->cells[kind];
  bool ok = c->reserved + c->logical_live <= hard;
  if (ok)
    c->hard_limit = hard;
  kova_rg_unlock();
  return ok;
}
static void publish(kova_resource_cell_t *c, uint64_t amount) {
  c->reserved -= amount;
  c->logical_live += amount;
  if (c->logical_live > c->peak)
    c->peak = c->logical_live;
}
// Persistent pages are owned directly by the scheduler root. A ticket here
// would retain the owner until its own destructor ran.
bool kova_metadata_locked(kova_resource_group_t *g, size_t n) {
  while (g->parent)
    g = g->parent;
  kova_resource_cell_t *c = &g->ledger->cells[PHYSICAL];
  if (!fits(c, n))
    return false;
  c->reserved += n;
  publish(c, n);
  return true;
}
void kova_ledger_snapshot_locked(kova_resource_group_t *g,
                                 kova_resource_group_snapshot_t *s) {
  kova_resource_cell_t *c = g->ledger->cells;
  s->physical_committed = c[PHYSICAL].logical_live;
  s->frame_bytes_live = c[KOVA_RES_FRAME_BYTES].logical_live;
  s->inflight_io = c[KOVA_RES_IO_BYTES].logical_live;
  s->cpu_ns = c[KOVA_RES_CPU].settled;
}

static bool above(kova_resource_cell_t *c, unsigned pct) {
  uint64_t cap = c->hard_limit;
  return cap && cap != UINT64_MAX &&
         c->logical_live + c->reserved >=
             cap / 100 * pct + (cap % 100 * pct + 99) / 100;
}
kova_pressure_t kova_rg_pressure(kova_resource_group_t *g) {
  kova_rg_lock();
  kova_pressure_t result =
      kova_rg_open_locked(g) ? KOVA_PRESSURE_NORMAL : KOVA_PRESSURE_DRAINING;
  for (; g; g = g->parent) {
    kova_resource_ledger_t *l = g->ledger;
    kova_pressure_t level = KOVA_PRESSURE_NORMAL;
    const unsigned threshold[] = {0, 70, 85, 95, 100};
    for (int i = 0; i < CELLS; i++) {
      for (int j = KOVA_PRESSURE_HARD; j > (int)level; j--) {
        if (j == KOVA_PRESSURE_HARD && l->pressure != KOVA_PRESSURE_HARD)
          continue;
        if (above(&l->cells[i], threshold[j] - (l->pressure >= j ? 5 : 0))) {
          level = j;
          break;
        }
      }
    }
    l->pressure = level;
    if (level > result)
      result = level;
  }
  kova_rg_unlock();
  return result;
}

static uint64_t amount(const kova_resource_request_t *r, unsigned i) {
  return i == PHYSICAL ? r->physical_bytes : r->amount[i];
}
// One authority gate serializes validation with publication and close.
// Validate the entire path first so partial admission never escapes.
int32_t kova_resource_reserve(kova_resource_group_t *g,
                              const kova_resource_request_t *r,
                              kova_resource_txn_t *t) {
  if (!g || !r || !t)
    return -1;
  memset(t, 0, sizeof(*t));
  kova_resource_group_t *path[KOVA_GROUP_MAX_DEPTH];
  unsigned depth = 0;
  for (kova_resource_group_t *p = g; p; p = p->parent)
    path[depth++] = p;
  kova_rg_lock();
  bool cleanup =
      r->amount[KOVA_RES_CLEANUP] && !r->amount[KOVA_RES_LIVE_TASK] &&
      !r->amount[KOVA_RES_TASK_RECORD] &&
      !r->amount[KOVA_RES_CHANNEL_STORAGE] && !r->amount[KOVA_RES_FD_HANDLE];
  if ((!cleanup && !kova_rg_open_locked(g)) || serial > UINT64_MAX - CELLS)
    goto fail;
  for (unsigned d = depth; d; d--) {
    kova_resource_ledger_t *l = path[d - 1]->ledger;
    for (unsigned i = 0; i < CELLS; i++) {
      if (!fits(&l->cells[i], amount(r, i))) {
        l->cells[i].rejected++;
        l->pressure = KOVA_PRESSURE_HARD;
        goto fail;
      }
    }
  }
  for (unsigned i = 0; i < CELLS; i++) {
    uint64_t n = amount(r, i);
    if (!n)
      continue;
    for (unsigned d = depth; d; d--)
      path[d - 1]->ledger->cells[i].reserved += n;
    atomic_fetch_add(&g->refs, 1);
    t->tickets[i] = (kova_resource_ticket_t){
        g->id, g->generation, n, ++serial, i, KOVA_TICKET_RESERVED, g};
  }
  kova_rg_unlock();
  return 0;
fail:
  kova_rg_unlock();
  return -1;
}
void kova_resource_commit(kova_resource_txn_t *t) {
  kova_rg_lock();
  for (unsigned i = 0; i < CELLS; i++) {
    kova_resource_ticket_t *q = &t->tickets[i];
    if (q->state != KOVA_TICKET_RESERVED)
      continue;
    for (kova_resource_group_t *g = q->owner; g; g = g->parent) {
      publish(&g->ledger->cells[i], q->amount);
      sync_frames(g, i);
    }
    atomic_store_explicit(&q->state, KOVA_TICKET_COMMITTED,
                          memory_order_release);
  }
  kova_rg_unlock();
}
static bool finish(kova_resource_ticket_t *q, uint64_t actual, bool rollback) {
  if (!q || actual > q->amount)
    return false;
  kova_rg_lock();
  uint32_t state = atomic_load(&q->state);
  if ((state != KOVA_TICKET_COMMITTED &&
       !(rollback && state == KOVA_TICKET_RESERVED)) ||
      !atomic_compare_exchange_strong_explicit(
          &q->state, &state,
          rollback ? KOVA_TICKET_ROLLED_BACK : KOVA_TICKET_SETTLED,
          memory_order_acq_rel, memory_order_acquire)) {
    kova_rg_unlock();
    return false;
  }
  for (kova_resource_group_t *g = q->owner; g; g = g->parent) {
    kova_resource_cell_t *c = &g->ledger->cells[q->kind];
    if (state == KOVA_TICKET_RESERVED)
      c->reserved -= q->amount;
    else
      c->logical_live -= q->amount;
    c->settled += actual;
    sync_frames(g, q->kind);
  }
  kova_rg_unlock();
  kova_rg_release(q->resource_id, q->generation);
  return true;
}
bool kova_resource_settle(kova_resource_ticket_t *q, uint64_t actual) {
  return finish(q, actual, false);
}
void kova_resource_rollback(kova_resource_txn_t *t) {
  for (unsigned i = 0; i < CELLS; i++)
    if (t->tickets[i].amount)
      finish(&t->tickets[i], 0, true);
}
kova_resource_txn_t *kova_txn_new(kova_resource_group_t *g,
                                  const kova_resource_request_t *r) {
  kova_resource_txn_t *t = malloc(sizeof(*t));
  if (t && kova_resource_reserve(g, r, t)) {
    free(t);
    return NULL;
  }
  return t;
}
kova_resource_ticket_t *kova_txn_ticket(kova_resource_txn_t *t, unsigned kind) {
  return kind < CELLS ? &t->tickets[kind] : NULL;
}
void kova_txn_end(kova_resource_txn_t *t) {
  if (!t)
    return;
  for (unsigned i = 0; i < CELLS; i++) {
    kova_resource_ticket_t *q = &t->tickets[i];
    if (q->amount && !kova_resource_settle(q, q->amount))
      finish(q, 0, true);
  }
  free(t);
}

// A slab token or task binding pins the whole path for these grouped deltas.
// Inline bytes overlap the task allocation and never touch PHYSICAL.

bool kova_frame_delta(kova_resource_group_t *g, size_t n, bool add,
                      bool inlined) {
  kova_rg_lock();
  if (add) {
    if (!kova_rg_open_locked(g))
      goto reject;
    for (kova_resource_group_t *p = g; p; p = p->parent) {
      kova_resource_cell_t *c = &p->ledger->cells[KOVA_RES_FRAME_BYTES];
      if (!fits(c, n)) {
        c->rejected++;
        p->ledger->pressure = KOVA_PRESSURE_HARD;
        goto reject;
      }
    }
  }
  for (; g; g = g->parent) {
    kova_resource_cell_t *c = &g->ledger->cells[KOVA_RES_FRAME_BYTES];
    kova_frame_counters_t *f = kova_rg_frames(g);
    if (add) {
      c->reserved += n;
      publish(c, n);
    } else {
      c->logical_live -= n;
      c->settled += n;
    }
    f->frame_live = c->logical_live;
    f->frame_peak = c->peak;
    if (inlined)
      f->inline_live += add ? n : 0 - n;
  }
  kova_rg_unlock();
  return true;
reject:
  kova_rg_unlock();
  return false;
}
