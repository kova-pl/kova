#include "kova/runtime/rt_internal.h"
#include "rt_resource_internal.h"
#include "task_envelope.h"
#include <string.h>

extern void kova_rg_lock(void);
extern void kova_rg_unlock(void);
extern bool kova_rg_open_locked(kova_resource_group_t *);
enum { PHYSICAL = KOVA_RES_COUNT, CELLS = PHYSICAL + 1 };
typedef struct {
  uint64_t last, credit, fraction;
} bucket_t;
typedef bool (*charge_fn)(int64_t, int64_t);
typedef void (*return_fn)(int64_t, int64_t);
struct kova_resource_ledger {
  int64_t ctrl, backing;
  charge_fn charge;
  return_fn uncharge, retire;
  bool sealed;
  bucket_t bytes, ops;
  kova_resource_cell_t cells[CELLS];
  kova_pressure_t pressure;
};
typedef struct {
  int64_t ctrl;
  charge_fn charge;
  return_fn uncharge;
  bool charged;
} physical_charge_t;

// Called under the ledger lock, including for root-owned sidecar pages.
// Seal even failed attempts. External callbacks always run outside the lock.
static physical_charge_t seal(kova_resource_ledger_t *l) {
  l->sealed = true;
  return (physical_charge_t){l->ctrl, l->charge, l->uncharge, false};
}
static bool try_charge(physical_charge_t *a, uint64_t bytes) {
  if (!a->charge)
    return true;
  a->charged = bytes <= INT64_MAX && a->charge(a->ctrl, (int64_t)bytes);
  return a->charged;
}
static void uncharge(physical_charge_t *a, uint64_t bytes) {
  if (a->charged)
    a->uncharge(a->ctrl, (int64_t)bytes);
}
struct kova_resource_txn {
  physical_charge_t physical;
  bool chunk, pending;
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
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
// One adapter per scheduler tree. Install before the first physical
// reservation. A child pins the root, including its immutable callbacks.
bool kova_rg_install(uint64_t id, uint64_t gen, uint64_t capacity, int64_t ctrl,
                     int64_t backing, charge_fn charge, return_fn uncharge,
                     return_fn retire) {
  kova_resource_group_t *g = kova_rg_get(id, gen);
  if (!g)
    return false;
  kova_rg_lock();
  kova_resource_ledger_t *l = g->ledger;
  kova_resource_cell_t *c = &l->cells[PHYSICAL];
  bool ok = !g->parent && kova_rg_open_locked(g) && !l->charge &&
            !l->sealed && ctrl && backing && charge && uncharge &&
            retire && capacity && capacity <= INT64_MAX;
  if (ok) {
    l->ctrl = ctrl;
    l->backing = backing;
    l->charge = charge;
    l->uncharge = uncharge;
    l->retire = retire;
    if (c->hard_limit > capacity)
      c->hard_limit = capacity;
  }
  kova_rg_unlock();
  kova_rg_put(id, gen);
  return ok;
}
void kova_ledger_retire(kova_resource_ledger_t *l) {
  if (l && l->retire) {
    uint64_t pages = l->cells[PHYSICAL].logical_live;
    if (pages)
      l->uncharge(l->ctrl, (int64_t)pages);
    l->retire(l->ctrl, l->backing);
  }
  keel_task_aligned_free(l);
}
static bool fits(kova_resource_cell_t *c, uint64_t n) {
  return n <= c->hard_limit - c->reserved - c->logical_live;
}
bool kova_rg_limit(kova_resource_group_t *g, unsigned kind, uint64_t hard) {
  if (kind >= CELLS)
    return false;
  kova_rg_lock();
  kova_resource_cell_t *c = &g->ledger->cells[kind];
  bool ok = kova_rg_open_locked(g) && c->reserved + c->logical_live <= hard &&
            !(kind == PHYSICAL && g->ledger->charge && hard > c->hard_limit);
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
// The root owns pages until retirement. Publish their provisional
// reservation without a ticket that would retain the root cyclically.
void *kova_page_new(kova_resource_group_t *g, size_t n) {
  while (g->parent)
    g = g->parent;
  kova_resource_ledger_t *l = g->ledger;
  kova_resource_cell_t *c = &l->cells[PHYSICAL];
  kova_rg_lock();
  physical_charge_t adapter = seal(l);
  if (!fits(c, n)) {
    kova_rg_unlock();
    return NULL;
  }
  c->reserved += n;
  kova_rg_unlock();
  void *page = try_charge(&adapter, n) ? calloc(1, n) : NULL;
  if (!page)
    uncharge(&adapter, n);
  kova_rg_lock();
  if (page)
    publish(c, n);
  else
    c->reserved -= n;
  kova_rg_unlock();
  return page;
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

bool kova_rg_set_limit(uint64_t id, uint64_t gen, uint32_t kind,
                       uint64_t hard) {
  kova_resource_group_t *g = kova_rg_get(id, gen);
  if (!g)
    return false;
  bool ok = kova_rg_limit(g, kind, hard);
  kova_rg_put(id, gen);
  return ok;
}
int32_t kova_rg_read_pressure(uint64_t id, uint64_t gen) {
  kova_resource_group_t *g = kova_rg_get(id, gen);
  if (!g)
    return -1;
  int32_t pressure = (int32_t)kova_rg_pressure(g);
  kova_rg_put(id, gen);
  return pressure;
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
  if (r->physical_bytes)
    t->physical = seal(path[depth - 1]->ledger);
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
  if (r->physical_bytes && !try_charge(&t->physical, r->physical_bytes)) {
    kova_resource_rollback(t);
    return -1;
  }
  return 0;
fail:
  kova_rg_unlock();
  return -1;
}
static void commit_locked(kova_resource_txn_t *t) {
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
}
void kova_resource_commit(kova_resource_txn_t *t) {
  kova_rg_lock();
  commit_locked(t);
  kova_rg_unlock();
}
// Transfer the first frame to the slab's aggregate live count. The
// physical ticket pins the group until the last frame has been released.
void kova_commit_chunk(kova_resource_txn_t *t, size_t reused) {
  kova_rg_lock();
  commit_locked(t);
  t->chunk = true;
  kova_resource_ticket_t *physical = &t->tickets[PHYSICAL];
  for (kova_resource_group_t *g = physical->owner; g; g = g->parent) {
    kova_frame_counters_t *f = kova_rg_frames(g);
    f->chunk_committed += physical->amount;
    f->retained_cache -= reused;
  }
  kova_resource_ticket_t *q = &t->tickets[KOVA_RES_FRAME_BYTES];
  uint32_t state = KOVA_TICKET_COMMITTED;
  if (!atomic_compare_exchange_strong_explicit(
          &q->state, &state, KOVA_TICKET_SETTLED, memory_order_acq_rel,
          memory_order_acquire))
    abort();
  kova_rg_unlock();
  kova_rg_put(q->resource_id, q->generation);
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
  // Tickets are borrowed in place from their issuing transaction.
  kova_resource_txn_t *t = NULL;
  if (q->kind == PHYSICAL)
    t = (void *)((char *)q - offsetof(kova_resource_txn_t, tickets[PHYSICAL]));
  for (kova_resource_group_t *g = q->owner; g; g = g->parent) {
    if (t && t->chunk) {
      kova_frame_counters_t *f = kova_rg_frames(g);
      f->chunk_committed -= q->amount;
      if (t->pending)
        f->pending_reclaim -= q->amount;
    }
    kova_resource_cell_t *c = &g->ledger->cells[q->kind];
    if (state == KOVA_TICKET_RESERVED)
      c->reserved -= q->amount;
    else
      c->logical_live -= q->amount;
    c->settled += actual;
    sync_frames(g, q->kind);
  }
  kova_rg_unlock();
  if (t)
    uncharge(&t->physical, q->amount);
  kova_rg_put(q->resource_id, q->generation);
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

void kova_chunk_end(kova_resource_txn_t *t, bool pending) {
  t->pending = pending;
  kova_txn_end(t);
}

// A slab token or task binding pins the whole path for these grouped deltas.
// Inline bytes overlap the task allocation and never touch PHYSICAL.

bool kova_frame_update(kova_resource_group_t *g, size_t n, bool add,
                       bool inlined, uint64_t cache_delta) {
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
    f->retained_cache += cache_delta;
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
bool kova_frame_delta(kova_resource_group_t *g, size_t n, bool add, bool inlined) {
  return kova_frame_update(g, n, add, inlined, 0);
}
extern int32_t kova_rg_current_checked(kova_resource_group_t **);

// One second of burst. Carry fractional tokens across calls so frequent
// unsuccessful probes cannot postpone the next refill indefinitely.
static void refill(bucket_t *b, uint64_t rate, uint64_t now) {
  const uint64_t second = 1000000000;
  uint64_t elapsed = now - b->last;
  if (!b->last || elapsed >= second || rate == UINT64_MAX) {
    b->credit = rate;
    b->fraction = 0;
  } else {
    uint64_t rem = (rate % second) * elapsed + b->fraction;
    uint64_t add = rate / second * elapsed + rem / second;
    b->credit = add >= rate - b->credit ? rate : b->credit + add;
    b->fraction = b->credit == rate ? 0 : rem % second;
  }
  b->last = now;
}
static void refund(kova_resource_group_t *g, uint64_t bytes, bool op) {
  kova_rg_lock();
  for (; g; g = g->parent) {
    bucket_t *b = &g->ledger->bytes;
    b->credit += bytes > g->io_bytes_per_sec - b->credit
                     ? g->io_bytes_per_sec - b->credit
                     : bytes;
    if (op && g->ledger->ops.credit < g->io_ops_per_sec)
      g->ledger->ops.credit++;
  }
  kova_rg_unlock();
}
// A credit stall is distinct from both socket ABIs' would-block statuses.
// Read on the issuing thread before yielding. UINT64_MAX means the request
// cannot fit a one-second burst, so waiting for readiness cannot help.
enum { KOVA_IO_CREDIT = -6 };
static KEEL_THREAD_LOCAL uint64_t refill_ns;
uint64_t kova_io_refill_ns(void) { return refill_ns; }

static void require_credit(bucket_t *b, uint64_t rate, uint64_t minimum) {
  if (b->credit >= minimum)
    return;
  if (minimum > rate) {
    refill_ns = UINT64_MAX;
    return;
  }
  // minimum is bounded by INT32_MAX. Round up without overflowing at
  // very high rates and take the latest deadline across both bucket paths.
  uint64_t units = (minimum - b->credit) * 1000000000 - b->fraction;
  uint64_t delay = 1 + (units - 1) / rate;
  uint64_t at = b->last > UINT64_MAX - delay ? UINT64_MAX : b->last + delay;
  if (at > refill_ns)
    refill_ns = at;
}

int kova_io_reserve(kova_resource_group_t *g, int32_t *size, bool datagram,
                    bool probe, void **out) {
  *out = NULL;
  refill_ns = 0;
  if (*size < 0)
    return -1;
  if (!g)
    return 0;
  uint64_t grant = !datagram && *size > 65536 ? 65536 : *size;
  uint64_t minimum = datagram ? grant : (grant != 0);
  kova_rg_lock();
  uint64_t now = keel_monotonic_now_ns();
  for (kova_resource_group_t *p = g; p; p = p->parent) {
    kova_resource_ledger_t *l = p->ledger;
    refill(&l->bytes, p->io_bytes_per_sec, now);
    refill(&l->ops, p->io_ops_per_sec, now);
    if (!probe)
      require_credit(&l->ops, p->io_ops_per_sec, 1);
    require_credit(&l->bytes, p->io_bytes_per_sec, minimum);
    if (grant > l->bytes.credit)
      grant = l->bytes.credit;
  }
  if (refill_ns) {
    kova_rg_unlock();
    return KOVA_IO_CREDIT;
  }
  for (kova_resource_group_t *p = g; p; p = p->parent) {
    p->ledger->bytes.credit -= grant;
    if (!probe)
      p->ledger->ops.credit--;
  }
  kova_rg_unlock();
  kova_resource_request_t r = {
      .amount = {[KOVA_RES_IO_BYTES] = grant, [KOVA_RES_IO_OUTSTANDING] = 1}};
  kova_resource_txn_t *t = kova_txn_new(g, &r);
  if (!t) {
    refund(g, grant, !probe);
    return -1;
  }
  kova_resource_commit(t);
  *size = (int32_t)grant;
  *out = t;
  return 0;
}
int64_t kova_io_end(void *pending, int64_t actual) {
  kova_resource_txn_t *t = pending;
  if (t) {
    kova_resource_ticket_t *q = &t->tickets[KOVA_RES_IO_BYTES];
    if (q->amount) {
      uint64_t n = actual > 0 ? (uint64_t)actual : 0;
      refund(q->owner, q->amount - n, false);
      kova_resource_settle(q, n);
    }
    kova_txn_end(t);
  }
  return actual;
}

// The hidden ticket travels with the allocation, including across task exits.
void *kova_ring_alloc(size_t bytes, size_t logical) {
  if (bytes > SIZE_MAX - sizeof(void *))
    return NULL;
  bytes += sizeof(void *);
  kova_resource_group_t *g;
  if (kova_rg_current_checked(&g))
    return NULL;
  kova_resource_request_t r = {.amount = {[KOVA_RES_CHANNEL_STORAGE] = logical},
                               .physical_bytes = bytes};
  kova_resource_txn_t *t = g ? kova_txn_new(g, &r) : NULL;
  if (g && !t)
    return NULL;
  kova_resource_txn_t **base = malloc(bytes);
  if (!base) {
    kova_txn_end(t);
    return NULL;
  }
  if (t)
    kova_resource_commit(t);
  *base = t;
  return base + 1;
}
void kova_ring_free(void *ptr) {
  if (!ptr)
    return;
  kova_resource_txn_t **base = (kova_resource_txn_t **)ptr - 1;
  kova_resource_txn_t *t = *base;
  free(base);
  kova_txn_end(t);
}

// The compact channel owns its allocation and cannot carry a prefix.
// Match kova_chan1_t in rt_stackless_park.c, including the platform lock.
// Keep ownership out of its frozen Ring prefix and waiter links.
typedef struct {
  uint64_t ring[5];
  keel_lightlock_t lock;
  uint32_t flags;
  uint64_t slot, reserved;
  void *peer, *queues[4];
} compact_layout_t;
typedef struct compact_owner {
  struct compact_owner *next;
  void *channel;
  kova_resource_txn_t ticket;
} compact_owner_t;
static compact_owner_t *compact[256];
static keel_lightlock_t compact_gate = KEEL_LIGHTLOCK_INIT;
extern void *kova_chan1_create(bool);
extern void kova_chan1_destroy(void *);
void *kova_owned_chan1_create(bool permits) {
  kova_resource_group_t *g;
  if (kova_rg_current_checked(&g))
    return NULL;
  if (!g)
    return kova_chan1_create(permits);
  compact_owner_t *o = malloc(sizeof(*o));
  if (!o)
    return NULL;
  kova_resource_request_t r = {
      .amount = {[KOVA_RES_CHANNEL_STORAGE] = sizeof(compact_layout_t)},
      .physical_bytes = sizeof(compact_layout_t)};
  if (kova_resource_reserve(g, &r, &o->ticket)) {
    free(o);
    return NULL;
  }
  o->channel = kova_chan1_create(permits);
  if (!o->channel) {
    kova_resource_rollback(&o->ticket);
    free(o);
    return NULL;
  }
  kova_resource_commit(&o->ticket);
  unsigned i = ((uintptr_t)o->channel >> 4) & 255;
  keel_lightlock_lock(&compact_gate);
  o->next = compact[i];
  compact[i] = o;
  keel_lightlock_unlock(&compact_gate);
  return o->channel;
}
void kova_owned_chan1_destroy(void *ptr) {
  unsigned i = ((uintptr_t)ptr >> 4) & 255;
  keel_lightlock_lock(&compact_gate);
  compact_owner_t **link = &compact[i];
  while (*link && (*link)->channel != ptr)
    link = &(*link)->next;
  compact_owner_t *o = *link;
  if (o)
    *link = o->next;
  keel_lightlock_unlock(&compact_gate);
  kova_chan1_destroy(ptr);
  if (o) {
    kova_resource_settle(&o->ticket.tickets[KOVA_RES_CHANNEL_STORAGE],
                         sizeof(compact_layout_t));
    kova_resource_settle(&o->ticket.tickets[PHYSICAL],
                         sizeof(compact_layout_t));
    free(o);
  }
}
