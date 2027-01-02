#include "kova/runtime/rt_wasm.h"
#include "rt_resource_internal.h"
#include "rt_stackless_internal.h"
#include "rt_sched_mail.h"
#undef NDEBUG
#include <assert.h>
extern void kova_reclaim_drain(void);
extern bool kova_rg_bind_current(uint64_t, uint64_t);
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_resource_group_t *kova_rg_get(uint64_t, uint64_t);
extern struct kova_resource_owner *kova_rg_owner(kova_resource_group_t *);
extern bool kova_rg_limit(kova_resource_group_t *, unsigned, uint64_t);
extern kova_frame_counters_t *kova_rg_frames(kova_resource_group_t *);

extern void *kova_heap_frame_alloc(kova_resource_group_t *, size_t,
                                   kova_resource_txn_t **);
extern void kova_heap_frame_free(void *, kova_resource_txn_t *);
#include "kova_pal_io.h"
#include "kova/runtime/rt_io.h"
extern uint64_t kova_fd_generation(int64_t);
extern int32_t kova_pal_socket_close_gen(int64_t, uint64_t);
extern void *kova_owned_chan1_create(bool);
extern void kova_owned_chan1_destroy(void *);
extern void *kova_ring_alloc(size_t, size_t);
extern void kova_ring_free(void *);
extern uint64_t kova_io_refill_ns(void);
extern int kova_io_begin(int64_t, int32_t *, bool, void **);
extern int64_t kova_io_end(void *, int64_t);
struct addrinfo;
extern struct addrinfo *kova_pal_net_addr_make(int32_t, const uint8_t *, uint16_t, bool);
extern void kova_pal_net_addr_free(struct addrinfo *);
extern int64_t kova_pal_net_open_for_owner(kova_resource_group_t *,
    const struct addrinfo *, bool, int64_t, uint64_t *);

static void offload_open(void *arg) {
  kova_resource_group_t *g = arg;
  const uint8_t loopback[] = {127, 0, 0, 1};
  struct addrinfo *addr = kova_pal_net_addr_make(4, loopback, 80, false);
  assert(addr);
  uint64_t gen;
  assert(kova_pal_net_open_for_owner(g, addr, false, -1, &gen) < 0 && !gen);
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  int64_t fd = kova_pal_net_open_for_owner(g, addr, false, -1, &gen);
  assert(fd >= 0 && gen && gen == kova_fd_generation(fd));
  assert(!kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  assert(!kova_pal_socket_close_gen(fd, gen));
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  kova_pal_net_addr_free(addr);
}
extern int64_t kova_pal_dns_socket(int32_t, bool);
extern void kova_pal_dns_close(int64_t);

extern int64_t kova_pal_net_open_gen(const struct addrinfo *, bool, int64_t, uint64_t *);
extern bool kova_pal_net_bind(int64_t, const struct addrinfo *, bool, uint64_t);
extern bool kova_pal_net_connect(int64_t, const struct addrinfo *, uint64_t);

static int64_t managed_address(bool udp, uint16_t port) {
  const uint8_t loopback[] = {127, 0, 0, 1};
  struct addrinfo *addr = kova_pal_net_addr_make(4, loopback, port, udp);
  assert(addr);
  uint64_t issued;
  int64_t fd = kova_pal_net_open_gen(addr, udp, -1, &issued);
  assert(fd >= 0 && issued && issued == kova_fd_generation(fd));
  assert(port ? kova_pal_net_connect(fd, addr, issued)
              : kova_pal_net_bind(fd, addr, udp, issued));
  kova_pal_net_addr_free(addr);
  return fd;
}

static void test_address_close(kova_resource_group_t *g) {
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 2));
  int64_t listener = managed_address(false, 0);
  int64_t port = kova_pal_socket_port(listener);
  assert(port > 0);
  int64_t client = managed_address(false, (uint16_t)port);
  assert(!kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  keel_tcp_close(client);
  assert(!kova_fd_generation(client) && kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  keel_tcp_close(listener);
  assert(!kova_fd_generation(listener) && kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));

  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  int64_t udp = managed_address(true, 0);
  assert(udp >= 0 && kova_fd_generation(udp));
  keel_udp_close(udp);
  assert(!kova_fd_generation(udp) && kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  for (int tcp = 0; tcp <= 1; ++tcp) {
    assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
    int64_t dns = kova_pal_dns_socket(4, tcp);
    assert(dns >= 0 && kova_fd_generation(dns));
    assert(!kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
    kova_pal_dns_close(dns);
    assert(!kova_fd_generation(dns) && kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  }

  // Exercise the no-reactor leaf, then reject a delayed close after reuse.
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  int64_t dns = kova_pal_dns_socket(4, false);
  uint64_t issued = kova_fd_generation(dns);
  assert(dns >= 0 && issued && !kova_pal_socket_close(dns));
  int64_t next = managed_address(true, 0);
  assert(kova_pal_socket_close_gen(next, issued) < 0);
  assert(kova_pal_socket_close_gen(next, 0) < 0);
  keel_udp_close(next);
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
}

static void test_pal(kova_resource_group_handle_t a) {
  kova_resource_group_t *g = kova_rg_get(a.id, a.generation);
  test_address_close(g);
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 1));
  int64_t fd = kova_pal_socket_open(true);
  assert(fd >= 0);
  uint64_t old = kova_fd_generation(fd);
  assert(old && kova_pal_socket_open(false) < 0);
  keel_task_ctx_t *saved = keel_sl_swap_ctx(NULL);
  int32_t whole = 17;
  void *offload = NULL;
  assert(kova_io_begin(fd, &whole, true, &offload) == -6);
  keel_sl_swap_ctx(saved);
  assert(kova_pal_socket_close(fd) < 0);
  assert(!kova_pal_socket_close_gen(fd, old));
  int64_t reused = kova_pal_socket_open(false);
#if !defined(_WIN32)
  assert(reused == fd);
#endif
  uint64_t next = kova_fd_generation(reused);
  assert(reused >= 0 && next && next != old);
  assert(kova_pal_socket_close_gen(reused, old) < 0);
  assert(kova_pal_socket_close(reused) < 0);
  assert(kova_fd_generation(reused) == next && kova_pal_socket_port(reused) >= 0);
  assert(!kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  assert(!kova_pal_socket_close_gen(reused, next));
  assert(kova_rg_limit(g, KOVA_RES_FD_HANDLE, 0));
  keel_os_thread_t worker;
  assert(keel_os_thread_start(&worker, offload_open, g));
  keel_os_thread_join(worker);
  assert(kova_rg_limit(g, KOVA_RES_CHANNEL_STORAGE, 80));
  void *ring = kova_ring_alloc(96, 80);
  assert(ring && !kova_ring_alloc(16, 1));
  kova_ring_free(ring);
  assert(!kova_owned_chan1_create(false));
  assert(kova_rg_limit(g, KOVA_RES_CHANNEL_STORAGE, 128));
  void *ch = kova_owned_chan1_create(true);
  assert(ch && kova_chan1_is(ch) && !kova_owned_chan1_create(false));
  kova_owned_chan1_destroy(ch);
  assert(kova_rg_limit(g, KOVA_RES_CHANNEL_STORAGE, 0));
  void *io = NULL;
  int32_t n = 17;
  assert(kova_io_begin(-1, &n, true, &io) == -6);
  assert(!kova_io_begin(-1, &n, false, &io) && n == 16);
  assert(kova_io_end(io, 0) == 0);
  assert(!kova_io_begin(-1, &n, true, &io) && n == 16);
  assert(kova_io_end(io, 3) == 3);
  assert(!kova_io_begin(-1, &n, false, &io) && n >= 13);
  kova_io_end(io, -1);
  kova_rg_put(a.id, a.generation);
}
extern void kova_rg_task_depths(kova_resource_group_t *,
                                kova_resource_group_snapshot_t *, uint64_t *,
                                uint64_t *);
static void migrate(void *arg) {
  keel_task_ctx_t *ctx = arg;
  keel_sl_swap_ctx(ctx);
  void *frame = keel_async_frame_alloc(128);
  assert(frame == keel_task_ctx_inline_frame(ctx));
  keel_async_frame_free(frame, 128);
  keel_sl_swap_ctx(NULL);
}
extern void *kova_task_transition_begin(keel_task_ctx_t *);
extern void kova_task_transition_end(void *);
extern bool kova_scheduler_frame_stats(void *, keel_sl_stats_t *);
extern bool kova_scheduler_snapshot(void *, kova_resource_group_snapshot_t *, uint64_t *);
static void test_park(kova_resource_group_handle_t h) {
  keel_sl_task_layout_t *t = kova_sl_task_alloc(256);
  assert(t);
  keel_task_ctx_t *ctx = (keel_task_ctx_t *)((char *)t + 256);
  keel_sl_swap_ctx(ctx);
  assert(kova_rg_bind_current(h.id, h.generation));
  keel_sl_swap_ctx(NULL);
  keel_os_thread_t th;
  assert(keel_os_thread_start(&th, migrate, ctx));
  keel_os_thread_join(th);
  kova_resource_group_snapshot_t s;
  void *cookie = kova_task_transition_begin(ctx);
  assert(cookie);
  atomic_store(&t->run.state, 2);
  atomic_store(&t->run.wait_linked, 1);
  kova_task_transition_end(cookie);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.running == 1 &&
         !s.parked);
  cookie = kova_task_transition_begin(ctx);
  atomic_store(&t->run.wait_linked, 0);
  atomic_store(&t->run.state, 0);
  kova_task_transition_end(cookie);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.parked == 1);
  cookie = kova_task_transition_begin(ctx);
  assert(kova_sl_tc_claim_scheduled(t));
  uint64_t gen = kova_sl_tc_begin_arm(t, NULL);
  assert(gen);
  kova_sl_task_set_wait_mode(t, KOVA_WAIT_MODE_ATOMIC, gen);
  kova_task_transition_end(cookie);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && !s.parked);
  cookie = kova_task_transition_begin(ctx);
  assert(kova_sl_tc_commit_park(t, gen) == KOVA_TC_PARK_PARKED);
  kova_task_transition_end(cookie);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.parked == 1);
  cookie = kova_task_transition_begin(ctx);
  kova_sl_tc_test_set_inflight(t, 1);
  assert(kova_sl_tc_wake_gen(t, gen) == KOVA_TC_WAKE_HELD);
  kova_task_transition_end(cookie);
  kova_resource_group_t *g = kova_rg_get(h.id, h.generation);
  uint64_t held = 0;
  s = (kova_resource_group_snapshot_t){0};
  kova_rg_task_depths(g, &s, NULL, &held);
  assert(!s.parked && held == 1);
  kova_rg_put(h.id, h.generation);
  cookie = kova_task_transition_begin(ctx);
  assert(kova_sl_tc_cancel_lease_release(t, gen));
  kova_task_transition_end(cookie);
  kova_sl_task_free((struct sl_task_view *)t);
}

static bool retry_socket(int64_t rc, uint64_t deadline) {
  if (rc != -3 && rc != -2)
    return false;
  assert(keel_monotonic_now_ns() < deadline);
  keel_wait_spin_yield();
  return true;
}

static void test_tcp_probe(void) {
  uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
  int64_t listener = kova_pal_socket_open(false);
  assert(listener >= 0 && kova_pal_socket_bind(listener, 0, true));
  int64_t sender = kova_pal_socket_open(false);
  assert(sender >= 0);
  int64_t rc = kova_pal_socket_connect(sender, kova_pal_socket_port(listener));
  assert(rc == 0 || rc == -3);
  int64_t receiver;
  do {
    receiver = kova_pal_socket_accept(listener);
  } while (retry_socket(receiver, deadline));
  assert(receiver >= 0 && kova_pal_socket_send(sender, "xy", 2, 0) == 2);
  char c;
  do {
    rc = kova_pal_socket_recv(receiver, &c, 1, true, false);
  } while (retry_socket(rc, deadline));
  assert(rc == 1);
  kova_resource_group_config_t config = {.weight = 1, .max_parallelism = 1,
      .io_bytes_per_sec = 16, .io_ops_per_sec = 1};
  kova_resource_group_handle_t h;
  assert(!kova_rg_create(&h, 0, 0, &config, &h));
  keel_task_ctx_t ctx = {0};
  keel_sl_swap_ctx(&ctx);
  assert(kova_rg_bind_current(h.id, h.generation));
  assert(kova_pal_socket_recv(receiver, &c, 1, true, false) == 1);
  assert(kova_pal_socket_recv(receiver, &c, 1, false, false) == 1 && c == 'x');
  assert(kova_pal_socket_recv(receiver, &c, 1, true, false) == 1 && c == 'y');
  uint64_t before = keel_monotonic_now_ns();
  assert(kova_pal_socket_recv(receiver, &c, 1, false, false) == -6);
  assert(kova_io_refill_ns() > before && kova_io_refill_ns() <= before + 1000000000);
  keel_async_slab_destroy(&ctx.arena);
  keel_sl_swap_ctx(NULL);
  kova_rg_release(h.id, h.generation);
  assert(!kova_pal_socket_close(receiver));
  assert(!kova_pal_socket_close(sender));
  assert(!kova_pal_socket_close(listener));
}

extern int64_t kova_pal_dns_recvfrom(int64_t, int32_t, const uint8_t *, uint16_t,
                                      uint8_t *, int32_t);
static void test_packet(uint64_t rate, int32_t capacity) {
  int64_t sender = kova_pal_socket_open(true);
  int64_t receiver = kova_pal_socket_open(true);
  assert(kova_pal_socket_bind(receiver, 0, false));
  assert(kova_pal_socket_bind(sender, 0, false));
  char packet[64] = {42};
  int64_t port = kova_pal_socket_port(receiver);
  assert(kova_pal_socket_send(sender, packet, sizeof(packet), port) == 64);
  assert(kova_pal_socket_send(sender, packet, sizeof(packet), port) == 64);
  kova_resource_group_config_t config = {.weight = 1, .max_parallelism = 1,
      .io_bytes_per_sec = rate, .io_ops_per_sec = 2};
  kova_resource_group_handle_t h;
  assert(!kova_rg_create(&h, 0, 0, &config, &h));
  keel_task_ctx_t ctx = {0};
  keel_sl_swap_ctx(&ctx);
  assert(kova_rg_bind_current(h.id, h.generation));
  char *buf = malloc(capacity);
  assert(buf);
  uint64_t deadline = keel_monotonic_now_ns() + 5000000000ULL;
  int64_t rc;
  do {
    rc = kova_pal_socket_recv(receiver, buf, capacity, false, true);
  } while (retry_socket(rc, deadline));
  assert(rc == 64 && buf[0] == 42);
  const uint8_t addr[] = {127, 0, 0, 1};
  do {
    rc = kova_pal_dns_recvfrom(receiver, 4, addr, kova_pal_socket_port(sender),
                               (uint8_t *)buf, capacity);
  } while (retry_socket(rc, deadline));
  assert(rc == 64);
  free(buf);
  keel_async_slab_destroy(&ctx.arena);
  keel_sl_swap_ctx(NULL);
  kova_rg_release(h.id, h.generation);
  assert(!kova_pal_socket_close(receiver));
  assert(!kova_pal_socket_close(sender));
}

extern int32_t kova_task_prepare(kova_resource_group_t *, size_t, void **);
extern int32_t kova_task_admit(keel_task_ctx_t *, void **);
extern bool kova_task_block_cache(keel_task_ctx_t *, void **);
extern void kova_task_block_evict(void **);
extern int32_t kova_rg_current_checked(kova_resource_group_t **);

extern void *kova_task_frame_alloc_checked(keel_task_ctx_t *, size_t, uint32_t,
                                            kova_resource_txn_t **);
extern void kova_task_frame_free_checked(keel_task_ctx_t *, void *, size_t, uint32_t,
                                         kova_resource_txn_t *);

static void test_native_frames(keel_task_ctx_t *ctx, kova_resource_group_t *g) {
  // No carrier TLS. Both inline and heap allocation must use this context.
  assert(kova_rg_limit(g, KOVA_RES_FRAME_BYTES, 16));
  void *slot = kova_task_frame_alloc_checked(ctx, 16, 0, NULL);
  assert(slot && slot == keel_task_ctx_inline_frame(ctx));
  kova_resource_txn_t *ticket = NULL;
  uint32_t heap = KEEL_CORO_HDR_HEAP_FALLBACK;
  assert(!kova_task_frame_alloc_checked(ctx, 16, heap, &ticket) && !ticket);
  assert(!kova_task_frame_alloc_checked(ctx, 16, 0, NULL));
  assert(kova_rg_limit(g, KOVA_RES_FRAME_BYTES, 288));
  void *branch = kova_task_frame_alloc_checked(ctx, 16, heap, &ticket);
  void *slab = kova_task_frame_alloc_checked(ctx, 256, 0, NULL);
  assert(branch && ticket && slab);
  assert(kova_rg_frames(g)->inline_live == 16 && kova_rg_frames(g)->heap_live == 16);
  assert(kova_rg_frames(g)->frame_live == 288);
  kova_task_frame_free_checked(ctx, branch, 16, heap, ticket);
  kova_task_frame_free_checked(ctx, slab, 256, 0, NULL);
  kova_task_frame_free_checked(ctx, slot, 16, 0, NULL);
  assert(!kova_rg_frames(g)->frame_live && !kova_rg_frames(g)->heap_live);
}

static void test_admission(void) {
  kova_resource_group_config_t config = {.weight = 1, .max_parallelism = 1};
  kova_resource_group_handle_t h;
  assert(!kova_rg_create(&h, 0, 0, &config, &h));
  kova_resource_group_t *g = kova_rg_get(h.id, h.generation);
  void *block = NULL;
  kova_sl_slab_stats_t stats;
  kova_sl_slab_stats_read(&stats);
  size_t bytes = stats.task_alloc_bytes;
  assert(kova_rg_limit(g, KOVA_RES_TASK_RECORD, 0));
  assert(kova_task_prepare(g, bytes, &block) == 1 && !block);
  assert(kova_rg_limit(g, KOVA_RES_TASK_RECORD, 1));
  assert(kova_rg_limit(g, KOVA_RES_COUNT, bytes - 1));
  assert(kova_task_prepare(g, bytes, &block) == 1 && !block);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, UINT64_MAX));
  assert(!kova_task_prepare(g, bytes, &block));
  kova_task_block_evict(&block); // Allocation failure rolls back both tickets.
  assert(kova_rg_limit(g, KOVA_RES_LIVE_TASK, 0));
  keel_sl_task_layout_t *view = kova_sl_task_alloc(256);
  assert(view);
  keel_task_ctx_t *ctx = (void *)((char *)view + 256);
  view->sched = (uintptr_t)&h;
  keel_sl_swap_ctx(ctx);
  kova_resource_group_t *owner;
  assert(kova_rg_current_checked(&owner) == 1 && !owner);
  assert(!kova_ring_alloc(8, 8) && kova_pal_socket_open(false) < 0);
  assert(!keel_async_frame_alloc(16));
  keel_sl_swap_ctx(NULL);
  assert(kova_rg_limit(g, KOVA_RES_LIVE_TASK, 1));
  assert(!kova_task_prepare(g, bytes, &block));
  assert(!kova_task_admit(ctx, &block) && !block);
  assert(kova_sched_sidecar(view));
  kova_resource_group_snapshot_t s;
  assert(kova_rg_snapshot(h.id, h.generation, &s));
  uint64_t total = s.physical_committed;
  assert(total > bytes && !s.retained_cache); // Also includes the sidecar page.
  assert(kova_rg_limit(g, KOVA_RES_COUNT, total));
  assert(kova_task_block_cache(ctx, &block));
  assert(!(view->sched_flags & KOVA_SCHED_SIDECAR));
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == bytes &&
         s.physical_committed == total);
  assert(kova_task_prepare(g, bytes + 1, &block) == 1);
  assert(!kova_task_prepare(g, bytes, &block));
  assert(!kova_task_admit(ctx, &block) && !block);
  assert(kova_sched_sidecar(view));
  assert(kova_rg_snapshot(h.id, h.generation, &s) && !s.retained_cache &&
         s.physical_committed == total);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, UINT64_MAX));
  test_native_frames(ctx, g);
  assert(kova_task_block_cache(ctx, &block));
  assert(!(view->sched_flags & KOVA_SCHED_SIDECAR));
  view->sched = 0;
  kova_sl_task_free((struct sl_task_view *)view);
  kova_task_block_evict(&block);
  kova_task_block_evict(&block);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && !s.retained_cache &&
         s.physical_committed == total - bytes);
  kova_rg_put(h.id, h.generation);
  kova_rg_release(h.id, h.generation);
}

extern void *kova_sl_sched_alloc(size_t, size_t);

static void test_slab_idle(void) {
  void *sched = kova_sl_sched_alloc(sizeof(keel_sl_sched_layout_t), 1);
  kova_resource_group_config_t config = {.weight = 1, .max_parallelism = 1};
  kova_resource_group_handle_t h;
  assert(sched && !kova_rg_create(sched, 0, 0, &config, &h));
  kova_resource_group_t *g = kova_rg_get(h.id, h.generation);
  kova_sl_slab_stats_t stats;
  kova_sl_slab_stats_read(&stats);
  size_t bytes = stats.task_alloc_bytes;
  enum { COUNT = 96 };
  void *tasks[COUNT];
  for (unsigned i = 0; i < COUNT; ++i) {
    size_t offset = offsetof(keel_sl_task_layout_t, bytes);
    tasks[i] = kova_sl_task_alloc_for_sched(sched, offset);
    void *token = NULL;
    assert(tasks[i] && !kova_task_prepare(g, bytes, &token));
    assert(!kova_task_admit((void *)((char *)tasks[i] + offset), &token));
  }
  for (unsigned i = 0; i < COUNT; ++i) kova_sl_task_free(tasks[i]);
  kova_resource_group_snapshot_t s;
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == COUNT * bytes);
  uint64_t total = s.physical_committed;
  uint64_t next = kova_sl_slab_idle(sched, 1);
  assert(next > 1 && kova_sl_slab_idle(sched, next - 1) == next);
  next = kova_sl_slab_idle(sched, next);
  assert(next && kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == 64 * bytes);
  next = kova_sl_slab_idle(sched, next);
  assert(!kova_sl_slab_idle(sched, next));
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == 32 * bytes);
  assert(s.physical_committed == total - 64 * bytes);
  kova_sl_sched_free(sched);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && !s.retained_cache);
  assert(s.physical_committed == total - COUNT * bytes);
  kova_rg_put(h.id, h.generation);
  kova_rg_release(h.id, h.generation);
}

extern void *kova_sl_sched_raw_ptr(uintptr_t);

static void fill_worker_cache(void *sched) {
  void *tasks[320];
  for (unsigned i = 0; i < 320; ++i) {
    tasks[i] = kova_sl_task_alloc_for_sched(sched, offsetof(keel_sl_task_layout_t, bytes));
    assert(tasks[i]);
  }
  for (unsigned i = 0; i < 320; ++i) kova_sl_task_free(tasks[i]);
}

static void test_park_trim(void) {
  keel_sl_sched_t *handle = keel_sl_sched_create(1, 0);
  keel_sl_sched_layout_t *sched = kova_sl_sched_raw_ptr((uintptr_t)handle);
  assert(sched && sched->pool);
  keel_ws_sched_t *pool = (void *)(uintptr_t)sched->pool;
  kova_sl_slab_stats_reset();
  assert(keel_ws_sched_spawn(pool, fill_worker_cache, sched) == KEEL_SPAWN_OK);
  uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
  kova_sl_slab_stats_t stats;
  do {
    assert(keel_monotonic_now_ns() < limit);
    keel_wait_spin_yield();
    kova_sl_slab_stats_read(&stats);
  } while (stats.task_slab_drain_frees < 320 - 32);
  assert(stats.task_slab_drain_frees == 320 - 32);
  keel_sl_sched_destroy(handle);
  kova_sl_slab_stats_read(&stats);
  assert(stats.task_slab_drain_frees == 320);
}

struct count_race_ctx {
  void *sched;
  atomic_bool stop;
};

static void count_live_loop(void *arg) {
  struct count_race_ctx *rc = arg;
  while (!atomic_load_explicit(&rc->stop, memory_order_acquire))
    (void)kova_sl_live_reg_count(rc->sched);
}

static void test_live_reg_count_trim_race(void) {
  void *sched = kova_sl_sched_alloc(sizeof(keel_sl_sched_layout_t), 1);
  assert(sched);
  struct count_race_ctx rc = {.sched = sched};
  atomic_init(&rc.stop, false);
  keel_os_thread_t reader;
  assert(keel_os_thread_start(&reader, count_live_loop, &rc));
  size_t offset = offsetof(keel_sl_task_layout_t, bytes);
  enum { COUNT = 128 };
  void *tasks[COUNT];
  for (unsigned round = 0; round < 32; ++round) {
    for (unsigned i = 0; i < COUNT; ++i) {
      tasks[i] = kova_sl_task_alloc_for_sched(sched, offset);
      assert(tasks[i]);
      kova_sl_live_reg_insert(sched, tasks[i]);
    }
    for (unsigned i = 0; i < COUNT; ++i) kova_sl_task_free(tasks[i]);
    uint64_t next = kova_sl_slab_idle(sched, 1);
    while (next) next = kova_sl_slab_idle(sched, next);
  }
  atomic_store_explicit(&rc.stop, true, memory_order_release);
  keel_os_thread_join(reader);
  assert(kova_sl_live_reg_count(sched) <= 32u);
  kova_sl_sched_free(sched);
}

static void test_completion_retained_cache(void) {
  void *sched = kova_sl_sched_alloc(sizeof(keel_sl_sched_layout_t), 1);
  kova_resource_group_config_t config = {.weight = 1, .max_parallelism = 1};
  kova_resource_group_handle_t h;
  assert(sched && !kova_rg_create(sched, 0, 0, &config, &h));
  kova_resource_group_t *g = kova_rg_get(h.id, h.generation);
  kova_sl_slab_stats_t stats;
  kova_sl_slab_stats_read(&stats);
  size_t bytes = stats.task_alloc_bytes;
  size_t offset = offsetof(keel_sl_task_layout_t, bytes);
  enum { COUNT = 96 };
  void *tasks[COUNT];
  for (unsigned i = 0; i < COUNT; ++i) {
    tasks[i] = kova_sl_task_alloc_for_sched(sched, offset);
    void *token = NULL;
    keel_task_ctx_t *ctx = (void *)((char *)tasks[i] + offset);
    assert(tasks[i] && !kova_task_prepare(g, bytes, &token));
    assert(!kova_task_admit(ctx, &token));
    // Exercise the production stackless completion ordering: destroy the arena
    // before calling kova_sl_task_free / kova_sl_task_release.
    keel_async_slab_destroy(&ctx->arena);
  }
  kova_resource_group_snapshot_t s;
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == COUNT * bytes);
  uint64_t total = s.physical_committed;
  assert(total >= COUNT * bytes);
  for (unsigned i = 0; i < COUNT; ++i) kova_sl_task_free(tasks[i]);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == COUNT * bytes &&
         s.physical_committed == total);
  uint64_t next = kova_sl_slab_idle(sched, 1);
  assert(next > 1 && kova_sl_slab_idle(sched, next - 1) == next);
  next = kova_sl_slab_idle(sched, next);
  assert(next && kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == 64 * bytes);
  next = kova_sl_slab_idle(sched, next);
  assert(!kova_sl_slab_idle(sched, next));
  assert(kova_rg_snapshot(h.id, h.generation, &s) && s.retained_cache == 32 * bytes);
  assert(s.physical_committed == total - 64 * bytes);
  kova_sl_sched_free(sched);
  assert(kova_rg_snapshot(h.id, h.generation, &s) && !s.retained_cache);
  assert(s.physical_committed == total - COUNT * bytes);
  kova_rg_put(h.id, h.generation);
  kova_rg_release(h.id, h.generation);
}

int main(void) {
  test_live_reg_count_trim_race();
  test_completion_retained_cache();
  test_slab_idle();
  test_park_trim();
  test_admission();
  test_packet(1024, 4096);
  test_packet(UINT64_MAX, 131072);
  test_tcp_probe();
  kova_resource_group_config_t c = {.weight = 1,
                                    .max_parallelism = 1,
                                    .io_bytes_per_sec = 16,
                                    .io_ops_per_sec = UINT64_MAX};
  kova_resource_group_handle_t a, b;
  assert(!kova_rg_create(&a, 0, 0, &c, &a));
  assert(!kova_rg_create(&b, 0, 0, &c, &b));
  kova_resource_group_t *g = kova_rg_get(b.id, b.generation);
  keel_async_slab_t slab;
  keel_async_slab_init(&slab, 0);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, 8));
  assert(!kova_owned_slab_alloc(&slab, 16, kova_rg_owner(g)));
  assert(!slab.current && !kova_rg_frames(g)->frame_live &&
         !kova_rg_frames(g)->frame_peak);
  assert(kova_rg_limit(g, KOVA_RES_COUNT, UINT64_MAX));
  void *first = kova_owned_slab_alloc(&slab, 32, kova_rg_owner(g));
  void *second = kova_owned_slab_alloc(&slab, 1024, kova_rg_owner(g));
  assert(first && second);
  keel_async_slab_free(&slab, first, 32);
  keel_async_slab_free(&slab, first, 32);
  assert(kova_rg_frames(g)->frame_live == 1024);
  keel_async_slab_free(&slab, second, 1024);
  assert(!kova_rg_frames(g)->frame_live &&
         kova_rg_frames(g)->retained_cache == 544);
  keel_async_slab_destroy(&slab);
  assert(!kova_rg_frames(g)->retained_cache);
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
  test_park(a);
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
    if (!i)
      test_pal(a);
    frames[i] = keel_async_frame_alloc(127);
    assert(frames[i] == tasks[i].data + KEEL_TASK_CTX_PAYLOAD_BYTES);
  }
  assert(kova_rg_snapshot(a.id, a.generation, &s) &&
         s.frame_bytes_live == 1280);
  keel_sl_stats_t local = {0};
  keel_async_slab_read_stats(&local);
  assert(local.frame_bytes_live == 1280);
  assert(kova_scheduler_frame_stats(&b, &local) && local.frame_bytes_live == 12288);
  assert(kova_scheduler_frame_stats(&a, &local) && local.frame_bytes_live == 1280);
  uint64_t peak;
  assert(kova_scheduler_snapshot(&a, &s, &peak) && s.frame_bytes_live == 1280 &&
         peak == 1280 && !s.parked);
  assert(kova_scheduler_snapshot(&b, &s, &peak) && s.frame_bytes_live == 12288 &&
         peak == 12320);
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
  kova_reclaim_drain();
  keel_async_slab_destroy(&slab);
  kova_reclaim_drain();
  assert(kova_rg_snapshot(b.id, b.generation, &s) && !s.frame_bytes_live &&
         !s.physical_committed);
  kova_rg_put(b.id, b.generation);
  kova_rg_release(b.id, b.generation);
}
