#include "kova/runtime/rt_internal.h"
#include "rt_resource_internal.h"

enum {
  INLINE_RECLAIM_CHUNKS = 2,
  RECLAIM_BATCH_CHUNKS = 8,
  RECLAIM_BATCH_BYTES = 262144,
  RECLAIM_BATCH_NS = 10000
};
typedef keel_async_slab_chunk_t chunk_t;
extern chunk_t **kova_reclaim_link(chunk_t *);
extern void kova_chunk_release(chunk_t *, bool);
extern void kova_chunk_pending(chunk_t *);

// Every token pre-reserves a queue link. No allocation, chain walk or
// thread creation on the destruction path. One consumer rotates long chains.
static keel_lightlock_t init_gate = KEEL_LIGHTLOCK_INIT;
static keel_os_mutex_t gate;
static keel_os_cond_t work;
static chunk_t *head, **tail = &head;
static bool started, active;
static _Atomic uint64_t oversized;
#ifdef KOVA_RT_TEST_HOOKS
static bool paused;
void kova_reclaim_pause(bool value) {
  keel_os_mutex_lock(&gate);
  paused = value;
  keel_os_cond_broadcast(&work);
  keel_os_mutex_unlock(&gate);
}
#else
#define paused false
#endif

static void enqueue(chunk_t *chain) {
  *tail = chain;
  tail = kova_reclaim_link(chain);
  *tail = NULL;
}
static chunk_t *batch(chunk_t *c, unsigned limit, bool pending) {
  uint64_t start = keel_monotonic_now_ns();
  size_t total = 0;
  for (unsigned i = 0; c && i < limit; i++) {
    size_t n = sizeof(*c) + c->capacity;
    if (i && (total >= RECLAIM_BATCH_BYTES || n > RECLAIM_BATCH_BYTES - total ||
              keel_monotonic_now_ns() - start >= RECLAIM_BATCH_NS))
      break;
    if (n > RECLAIM_BATCH_BYTES)
      atomic_fetch_add(&oversized, 1);
    total += n;
    chunk_t *prev = c->prev;
    kova_chunk_release(c, pending);
    c = prev;
  }
  return c;
}
static void consume(void *unused) {
  (void)unused;
  keel_os_mutex_lock(&gate);
  for (;;) {
    while (!head || paused)
      keel_os_cond_wait(&work, &gate, 0);
    chunk_t *chain = head;
    head = *kova_reclaim_link(chain);
    if (!head)
      tail = &head;
    active = true;
    keel_os_mutex_unlock(&gate);
    chain = batch(chain, RECLAIM_BATCH_CHUNKS, true);
    keel_os_mutex_lock(&gate);
    if (chain)
      enqueue(chain);
    active = false;
    if (!head)
      keel_os_cond_broadcast(&work);
  }
}

bool kova_reclaim_prepare(void) {
  keel_lightlock_lock(&init_gate);
  if (!started && keel_os_mutex_init(&gate)) {
    if (keel_os_cond_init(&work)) {
      keel_os_thread_t thread;
      started = keel_os_thread_start(&thread, consume, NULL);
      if (started)
        keel_os_thread_detach(thread);
      else
        keel_os_cond_destroy(&work);
    }
    if (!started)
      keel_os_mutex_destroy(&gate);
  }
  bool ok = started;
  keel_lightlock_unlock(&init_gate);
  return ok;
}
void kova_reclaim_submit(chunk_t *chain) {
  chain = batch(chain, INLINE_RECLAIM_CHUNKS, false);
  if (!chain)
    return;
  kova_chunk_pending(chain);
  keel_os_mutex_lock(&gate);
  enqueue(chain);
  keel_os_cond_broadcast(&work);
  keel_os_mutex_unlock(&gate);
}
void kova_reclaim_drain(void) {
  keel_lightlock_lock(&init_gate);
  bool ready = started;
  keel_lightlock_unlock(&init_gate);
  if (!ready)
    return;
  keel_os_mutex_lock(&gate);
  while (head || active)
    keel_os_cond_wait(&work, &gate, 0);
  keel_os_mutex_unlock(&gate);
}
uint64_t kova_reclaim_oversized(void) { return atomic_load(&oversized); }
