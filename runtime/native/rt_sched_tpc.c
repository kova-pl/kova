// verify_cmd: cc -std=c11 -Wall -Wextra -Iruntime/abi/include -Iruntime/native -Iruntime/obs -c runtime/native/rt_sched_tpc.c -o /tmp/c2_tpc.o && python3 -B -m py_compile tests/g11/1d/run_diff_matrix.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
#include "rt_sched_tpc.h"
#include "rt_sched_precise.h"
#include "obs_runtime_hooks.h"
#include "kova/runtime/rt_conc.h"
#include <stdlib.h>

extern int64_t kova_tpc_pump(int64_t manager, uint64_t end, bool integrated);
extern int64_t kova_vthread_cleanup_until(int64_t manager, uint64_t end);
extern int32_t kova_local_sched_step(keel_local_sched_t* local);

// A control packet can be lost after the owner has already entered poll.
// Bound even idle polls so recovery never needs another publisher.
#define IDLE_POLL_NS UINT64_C(50000000)
#define CLOSED_BIT (UINT64_C(1) << 63)

typedef struct {
    keel_coro_fn_t run, discard;
    void* payload;
} message_t;

typedef struct {
    atomic_bool ready;
    message_t message;
    uint64_t sender;
} slot_t;

typedef struct {
    slot_t* slots;
    uint64_t incarnation;
    uint32_t capacity;
    _Atomic uint64_t head, tail;
} ring_t;

struct keel_sched_tpc {
    ring_t lanes[KOVA_TPC_LANES];
    uint64_t incarnation;
    uint32_t capacity, rotation;
    _Atomic uint32_t ordinary;
    _Atomic uint64_t publishers, epoch;
    atomic_bool waiting, signal_failed;
    void* bound;
    keel_local_sched_t* local;
    bool poll_failed, was_owner_only;
    int64_t manager;
    keel_reactor_t* reactor;
    bool driving, in_wait;
    kova_tpc_group_t* group;
    keel_os_thread_t thread;
    uint32_t id;
    int32_t cpu;
    kova_tpc_affinity_t affinity;
};

struct kova_tpc_group {
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    uint32_t count, started, capacity;
    kova_tpc_signal_fn signal;
    bool strict, failed, launched, joined;
    atomic_bool stopping, cancel;
    _Atomic uint64_t admission_failures;
    keel_sched_tpc_t shards[];
};

static KEEL_THREAD_LOCAL keel_sched_tpc_t* current;

int64_t kova_tpc_current_id(void) {
    return current ? (int64_t)current->id : -1;
}

int32_t kova_tpc_cpu(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? g->shards[id].cpu : -1;
}

int32_t kova_tpc_affinity(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? (int32_t)g->shards[id].affinity : -1;
}

bool kova_tpc_driving(void) {
    return current && current->driving;
}

int64_t kova_tpc_local_manager(void) {
    return current ? current->manager : 0;
}

uint32_t kova_tpc_local_capacity(void) {
    return current && current->group ? current->group->capacity : 0;
}

keel_reactor_t* kova_tpc_local_reactor(void) {
    return current ? current->reactor : NULL;
}

keel_sched_tpc_t* kova_tpc_endpoint(kova_tpc_group_t* g, uint32_t id) {
    return g && id < g->count ? &g->shards[id] : NULL;
}

static bool mailbox_init(keel_sched_tpc_t* s, uint32_t capacity) {
    // One allocation, independent ticket sequences. Control and completion
    // each have an urgent turn in reserve even at ordinary saturation.
    size_t count = 32 + 2 * (size_t)capacity;
    slot_t* slots = calloc(count, sizeof(*slots));
    if (!slots) return false;
    for (size_t i = 0; i < count; ++i) atomic_init(&slots[i].ready, false);
    for (unsigned i = 0; i < KOVA_TPC_LANES; ++i) {
        ring_t* ring = &s->lanes[i];
        ring->capacity = i < KOVA_TPC_NORMAL ? 16 : capacity;
        ring->slots = slots;
        slots += ring->capacity;
        atomic_init(&ring->head, 0);
        atomic_init(&ring->tail, 0);
    }
    s->capacity = capacity;
    s->incarnation = obs_next_incarnation();
    atomic_init(&s->ordinary, 0);
    atomic_init(&s->epoch, 0);
    atomic_init(&s->publishers, 0);
    atomic_init(&s->waiting, false);
    atomic_init(&s->signal_failed, false);
    return true;
}

bool kova_tpc_waiting(keel_sched_tpc_t* s) {
    return s && atomic_load(&s->waiting);
}

static void mailbox_edge(keel_sched_tpc_t* s, bool receive, uint64_t head, uint64_t tail,
                         uint64_t ticket, uint64_t peer, uint16_t outcome) {
    if (!kova_obs_active()) return;
    const keel_task_envelope_64b_t* e = keel_obs_task_envelope_current();
    obs_identity_v3_t id = obs_task_identity(e ? e->task_id_gen : 0, e);
    obs_extension_v3_t ext = {.resource_id=s->incarnation, .resource_incarnation=s->incarnation,
        .op_ticket=ticket, .aux=ticket, .detail=outcome, .flags=OBS_RESOURCE | OBS_TICKET,
        .peer_task_id64=peer, .peer_incarnation=peer};
    if (peer) ext.flags |= OBS_PEER;
    if (receive) ext.flags |= OBS_TERMINAL | (outcome ? OBS_CANCELLED : OBS_WIN);
    if (outcome == 2) ext.flags = OBS_RESOURCE | OBS_TERMINAL | OBS_CANCELLED;
    obs_edge(OBS_TPC + receive, &id, head, tail, ext);
}

static void wake_owner(keel_sched_tpc_t* s) {
    kova_tpc_signal_fn signal = s->group ? s->group->signal : kova_reactor_local_signal;
    bool ok = signal(s->reactor);
    atomic_store(&s->signal_failed, !ok);
    if (!ok) atomic_store(&s->waiting, true);
}

static void published(void* owner) {
    keel_sched_tpc_t* s = owner;
    atomic_fetch_add_explicit(&s->epoch, 1, memory_order_seq_cst);
    if (atomic_exchange_explicit(&s->waiting, false, memory_order_seq_cst)) wake_owner(s);
}

#ifdef KOVA_RT_TEST_HOOKS
static KEEL_THREAD_LOCAL void (*reserved)(uint32_t);
void kova_tpc_on_reserve(void (*hook)(uint32_t)) { reserved = hook; }
#endif

static bool admit_ordinary(keel_sched_tpc_t* s) {
    uint32_t n = atomic_load(&s->ordinary);
    do {
        if (n >= s->capacity) return false;
    } while (!atomic_compare_exchange_weak(&s->ordinary, &n, n + 1));
    return true;
}

// The high bit seals admission. Lower bits pin the reactor through the
// final control wake, including a producer preempted after reserving a slot.
static int32_t publish(keel_sched_tpc_t* s, uint32_t lane, message_t message) {
    if (!s || !message.run || lane >= KOVA_TPC_LANES) return KOVA_TPC_INVALID;
    uint64_t refs = atomic_load(&s->publishers);
    do {
        if (refs & CLOSED_BIT) return KOVA_TPC_CLOSED;
    } while (!atomic_compare_exchange_weak(&s->publishers, &refs, refs + 1));

    int32_t status = KOVA_TPC_CLOSED;
    if (!s->group || !atomic_load(&s->group->stopping)) {
        ring_t* ring = &s->lanes[lane];
        bool ordinary = lane >= KOVA_TPC_NORMAL;
        status = KOVA_TPC_FULL;
        if (!ordinary || admit_ordinary(s)) {
            uint64_t ticket = atomic_load(&ring->tail);
            for (;;) {
                uint64_t head = atomic_load(&ring->head);
                if (ticket - head >= ring->capacity) {
                    if (ticket == atomic_load(&ring->tail)) break;
                    ticket = atomic_load(&ring->tail);
                    continue;
                }
                if (!atomic_compare_exchange_weak(&ring->tail, &ticket, ticket + 1)) continue;
#ifdef KOVA_RT_TEST_HOOKS
                if (reserved) reserved(lane);
#endif
                slot_t* slot = &ring->slots[ticket % ring->capacity];
                slot->message = message;
                const keel_task_envelope_64b_t* e = kova_obs_active() ? keel_obs_task_envelope_current() : NULL;
                slot->sender = e ? e->task_id_gen : 0;
                mailbox_edge(s, false, head, ticket + 1, ticket, 0, 0);
                atomic_store_explicit(&slot->ready, true, memory_order_release);
                published(s);
                status = KOVA_TPC_ACCEPTED;
                break;
            }
            if (ordinary && status != KOVA_TPC_ACCEPTED) atomic_fetch_sub(&s->ordinary, 1);
        }
    }
    if (status != KOVA_TPC_ACCEPTED) {
        ring_t* r = &s->lanes[lane];
        mailbox_edge(s, false, atomic_load(&r->head), atomic_load(&r->tail), 0, 0, 2);
    }
    atomic_fetch_sub(&s->publishers, 1);
    return status;
}

int32_t kova_tpc_send_lane(kova_tpc_group_t* g, uint32_t id, uint32_t lane,
                           keel_coro_fn_t run, keel_coro_fn_t discard, void* payload) {
    return publish(kova_tpc_endpoint(g, id), lane, (message_t){run, discard, payload});
}

int32_t kova_tpc_send(kova_tpc_group_t* g, uint32_t id, keel_coro_fn_t run,
                      keel_coro_fn_t discard, void* payload) {
    return kova_tpc_send_lane(g, id, KOVA_TPC_NORMAL, run, discard, payload);
}

bool kova_sched_shard_submit(keel_sched_tpc_t* s, keel_coro_fn_t entry, void* arg) {
    return publish(s, KOVA_TPC_NORMAL, (message_t){entry, NULL, arg}) == KOVA_TPC_ACCEPTED;
}

static bool pending(keel_sched_tpc_t* s) {
    for (unsigned i = 0; i < KOVA_TPC_LANES; ++i) {
        ring_t* ring = &s->lanes[i];
        if (atomic_load(&ring->slots[atomic_load(&ring->head) % ring->capacity].ready)) return true;
    }
    return false;
}

#ifdef KOVA_RT_TEST_HOOKS
static KEEL_THREAD_LOCAL uint64_t (*turn_clock)(void);
void kova_tpc_set_clock(uint64_t (*clock)(void)) { turn_clock = clock; }
#endif

static uint64_t turn_now(void) {
#ifdef KOVA_RT_TEST_HOOKS
    if (turn_clock) return turn_clock();
#endif
    return keel_monotonic_now_ns();
}

static uint64_t phase_end(uint64_t budget) {
    uint64_t now = turn_now();
    return UINT64_MAX - now < budget ? UINT64_MAX : now + budget;
}

static void receive(keel_sched_tpc_t* s, bool urgent) {
    static const uint8_t order[] = {KOVA_TPC_CONTROL, KOVA_TPC_COMPLETION, KOVA_TPC_NORMAL,
                                    KOVA_TPC_COMPLETION, KOVA_TPC_NORMAL, KOVA_TPC_BACKGROUND};
    unsigned width = urgent ? 2 : sizeof(order);
    unsigned cursor = s->rotation % width;
    unsigned limit = urgent ? 16 : 32;
    uint64_t end = phase_end(urgent ? 10000 : 20000);
    unsigned missed = 0;
    while (limit && missed < width && turn_now() < end) {
        unsigned lane = order[cursor];
        cursor = (cursor + 1) % width;
        ring_t* ring = &s->lanes[lane];
        uint64_t head = atomic_load(&ring->head);
        slot_t* slot = &ring->slots[head % ring->capacity];
        if (!atomic_load_explicit(&slot->ready, memory_order_acquire)) {
            ++missed;
            continue;
        }
        if (turn_now() >= end) break;
        missed = 0;
        --limit;
        message_t m = slot->message;
        uint64_t sender = slot->sender;
        atomic_store(&slot->ready, false);
        atomic_store(&ring->head, head + 1);
        if (lane >= KOVA_TPC_NORMAL) atomic_fetch_sub(&s->ordinary, 1);
        bool cancel = m.discard && s->group && atomic_load(&s->group->cancel);
        mailbox_edge(s, true, head, atomic_load(&ring->tail), head, sender, cancel ? 1 : 0);
        (cancel ? m.discard : m.run)(m.payload);
        if (turn_now() >= end) break;
    }
    if (!urgent) s->rotation = (s->rotation + 1) % width;
}

static int64_t pump(keel_sched_tpc_t* s) {
    if (!s->local) {
        if (!s->bound) {
            void* sl = kova_vthread_local_stackless(s->manager);
            if (sl && kova_sl_local_bind_wake(sl, published, s)) s->bound = sl;
        }
        return kova_tpc_pump(s->manager, phase_end(25000), s->bound != NULL);
    }
    uint64_t end = phase_end(25000);
    unsigned n = 0;
    for (; n < 32 && turn_now() < end; ++n) {
        int32_t step = kova_local_sched_step(s->local);
        if (step < 0) return -2;
        if (!step) break;
        if (turn_now() >= end) return 0;
    }
    if (n) return 0;
    return keel_local_sched_stats(s->local).active_tasks ? 100000 : -1;
}

bool kova_tpc_wait_begin(void) {
    if (!current || current->in_wait) return false;
    current->in_wait = true;
    return true;
}

void kova_tpc_wait_end(void) {
    current->in_wait = false;
}

// Mailbox consumers and native peers run to return. Leave them queued for
// the outer drive. A native caller can advance its attached stackless lane
// by one step. A stackless caller is already draining that lane.
bool kova_tpc_io_step(void) {
    keel_sched_tpc_t* s = current;
    if (!s || !s->driving || !s->in_wait || s->poll_failed ||
        (atomic_load(&s->publishers) & CLOSED_BIT)) return false;
    ready_task_t* caller = keel_sl_current_ctx() ? NULL : kova_sched_current_ready_task();
    bool progressed = false;
    if (caller) {
        ready_sched_t* sched = caller->sched;
        void* peer = atomic_load_explicit(&sched->local_peer, memory_order_acquire);
        progressed = peer && sched->local_step(peer) > 0;
    }
    return kova_reactor_local_turn(s->reactor, progressed ? 0 : 100000);
}

int32_t kova_sched_shard_drive(keel_sched_tpc_t* s, uint64_t deadline_ns) {
    if (!s || current != s || s->driving || s->in_wait || (s->local && s->local->draining)) return -1;
    s->driving = true;
    receive(s, true);
    receive(s, false);
    int64_t delay = pump(s);
    if (delay == -2) { s->driving = false; return -1; }
    uint64_t ns = delay < 0 ? IDLE_POLL_NS : (uint64_t)delay;
    if (!s->local) {
        int64_t cleaned = kova_vthread_cleanup_until(s->manager, phase_end(10000));
        if (cleaned < 0) { s->driving = false; return -1; }
        if (cleaned) ns = 0;
    }
    uint64_t epoch = atomic_load_explicit(&s->epoch, memory_order_acquire);
    if (ns) atomic_store_explicit(&s->waiting, true, memory_order_seq_cst);
    uint64_t refs = atomic_load(&s->publishers);
    bool mail = pending(s);
    uint64_t next = s->local ? kova_local_next_deadline(s->local)
                             : kova_vthread_next_deadline(s->manager);
    if (deadline_ns && deadline_ns < next) next = deadline_ns;
    uint64_t left = kova_precise_delay(turn_now(), next, mail);
    if (left < ns) ns = left;
    if (epoch != atomic_load_explicit(&s->epoch, memory_order_seq_cst)) ns = 0;
    if (atomic_load(&s->signal_failed) && delay >= 0 && ns > 100000) ns = 100000;
    bool done = refs == CLOSED_BIT && !mail && delay == -1;
    if (mail || (refs & CLOSED_BIT && refs != CLOSED_BIT)) ns = 0;
    if (!done && !s->poll_failed && !kova_reactor_local_turn(s->reactor, ns)) {
        // The reactor failed all waiters. Still pump their teardown and
        // account for messages whose ownership already transferred.
        s->poll_failed = true;
        if (s->group) kova_tpc_shutdown(s->group);
        else atomic_fetch_or(&s->publishers, CLOSED_BIT);
    }
    atomic_store(&s->waiting, false);
    s->driving = false;
    return done ? 0 : 1;
}

keel_sched_tpc_t* kova_sched_shard_create(keel_local_sched_t* owner, uint32_t id) {
    if (current || !owner || !keel_os_thread_is_current(owner->owner) || owner->draining ||
        owner->ready.tpc || keel_local_sched_stats(owner).active_tasks) return NULL;
    keel_sched_tpc_t* s = calloc(1, sizeof(*s));
    if (!s) return NULL;
    if (!mailbox_init(s, 256) || !(s->reactor = kova_reactor_local_create())) {
        free(s->lanes[0].slots);
        free(s);
        return NULL;
    }
    s->id = id;
    s->local = owner;
    s->was_owner_only = owner->owner_only;
    owner->owner_only = true;
    owner->ready.tpc = s;
    current = s;
    return s;
}

static void seal_and_drain_publishers(keel_sched_tpc_t* s) {
    atomic_fetch_or_explicit(&s->publishers, CLOSED_BIT, memory_order_acq_rel);
    while (atomic_load_explicit(&s->publishers, memory_order_acquire) != CLOSED_BIT)
        keel_wait_spin_yield();
}

void kova_sched_shard_close(keel_sched_tpc_t* s) {
    if (!s || current != s) return;
    if (s->group) { kova_tpc_shutdown(s->group); return; }
    if (s->driving || s->in_wait || s->local->draining) return;
    atomic_fetch_or_explicit(&s->publishers, CLOSED_BIT, memory_order_acq_rel);
    while (kova_sched_shard_drive(s, 0) > 0) {}
    seal_and_drain_publishers(s);
    s->local->ready.tpc = NULL;
    s->local->owner_only = s->was_owner_only;
    keel_reactor_t* reactor = s->reactor;
    s->reactor = NULL;
    if (reactor) keel_reactor_destroy(reactor);
    current = NULL;
}

void kova_tpc_release_endpoint(keel_sched_tpc_t* s) {
    if (s && !s->group && atomic_load(&s->publishers) == CLOSED_BIT && current != s) {
        free(s->lanes[0].slots);
        free(s);
    }
}

static void carrier(void* arg) {
    keel_sched_tpc_t* s = current = arg;
    kova_tpc_group_t* g = s->group;
    s->affinity = kova_tpc_bind(s->id, &s->cpu);
    if (!g->strict || s->affinity == KOVA_TPC_PINNED) {
        s->reactor = kova_reactor_local_create();
        if (s->reactor) s->manager = keel_vthread_local_create(0);
    }
    keel_os_mutex_lock(&g->gate);
    if (!s->manager) g->failed = true;
    ++g->started;
    keel_os_cond_broadcast(&g->changed);
    // A failed initial poll can initiate shutdown. Publish the whole
    // launched prefix before a carrier may inspect its peers' reactors.
    while (!g->launched) keel_os_cond_wait(&g->changed, &g->gate, 0);
    keel_os_mutex_unlock(&g->gate);

    if (s->manager) {
        while (kova_sched_shard_drive(s, 0) > 0) {}
        if (s->bound) kova_sl_local_unbind_wake(s->bound);
        keel_vthread_destroy(s->manager);
    }
    // Always seal admission and drain active publishers (even on error exit)
    // before clearing s->reactor and destroying the reactor.
    seal_and_drain_publishers(s);
    // Serialize teardown with the shutdown broadcast, never with submission.
    keel_os_mutex_lock(&g->gate);
    keel_reactor_t* reactor = s->reactor;
    s->reactor = NULL;
    keel_os_mutex_unlock(&g->gate);
    if (reactor) keel_reactor_destroy(reactor);
    current = NULL;
}

void kova_tpc_shutdown(kova_tpc_group_t* g) {
    if (!g) return;
    keel_os_mutex_lock(&g->gate);
    if (!atomic_exchange(&g->stopping, true)) {
        for (uint32_t i = 0; i < g->started; ++i) {
            atomic_fetch_or(&g->shards[i].publishers, CLOSED_BIT);
            if (g->shards[i].reactor) wake_owner(&g->shards[i]);
        }
    }
    keel_os_mutex_unlock(&g->gate);
}

void kova_tpc_cancel_pending(kova_tpc_group_t* g) {
    if (g) atomic_store(&g->cancel, true);
    kova_tpc_shutdown(g);
}

void kova_tpc_admission_failed(void) {
    atomic_fetch_add(&current->group->admission_failures, 1);
}

uint64_t kova_tpc_admission_failures(kova_tpc_group_t* g) {
    return atomic_load(&g->admission_failures);
}

static bool join_carriers(kova_tpc_group_t* g) {
    if (!g || (current && current->group == g)) return false;
    if (!g->joined) {
        kova_tpc_shutdown(g);
        for (uint32_t i = 0; i < g->started; ++i) keel_os_thread_join(g->shards[i].thread);
        g->joined = true;
    }
    return true;
}

bool kova_tpc_join(kova_tpc_group_t* g) {
    return join_carriers(g) && !kova_tpc_admission_failures(g);
}

void kova_tpc_destroy(kova_tpc_group_t* g) {
    if (!join_carriers(g)) return;
    for (uint32_t i = 0; i < g->count && g->shards[i].lanes[0].slots; ++i) free(g->shards[i].lanes[0].slots);
    keel_os_cond_destroy(&g->changed);
    keel_os_mutex_destroy(&g->gate);
    free(g);
}

kova_tpc_group_t* kova_tpc_start(uint32_t count, uint32_t capacity, bool strict) {
    return kova_tpc_start_with_signal(count, capacity, strict, kova_reactor_local_signal);
}

kova_tpc_group_t* kova_tpc_start_with_signal(uint32_t count, uint32_t capacity, bool strict,
                                             kova_tpc_signal_fn signal) {
    if (!signal) return NULL;
    size_t n = count;
    if (!n || !capacity || n > (SIZE_MAX - sizeof(kova_tpc_group_t)) / sizeof(keel_sched_tpc_t))
        return NULL;
    kova_tpc_group_t* g = calloc(1, sizeof(*g) + n * sizeof(*g->shards));
    if (!g) return NULL;
    if (!keel_os_mutex_init(&g->gate)) { free(g); return NULL; }
    if (!keel_os_cond_init(&g->changed)) {
        keel_os_mutex_destroy(&g->gate);
        free(g);
        return NULL;
    }
    atomic_init(&g->stopping, false);
    g->count = count;
    g->capacity = capacity;
    g->signal = signal;
    atomic_init(&g->cancel, false);
    atomic_init(&g->admission_failures, 0);
    g->strict = strict;
    uint32_t launched = 0;
    for (; launched < count; ++launched) {
        keel_sched_tpc_t* s = &g->shards[launched];
        s->group = g;
        s->id = launched;
        if (!mailbox_init(s, capacity)) break;
        if (!keel_os_thread_start(&s->thread, carrier, s)) break;
    }
    keel_os_mutex_lock(&g->gate);
    while (g->started != launched) keel_os_cond_wait(&g->changed, &g->gate, 0);
    g->launched = true;
    keel_os_cond_broadcast(&g->changed);
    keel_os_mutex_unlock(&g->gate);
    if (launched != count || g->failed) {
        kova_tpc_destroy(g);
        return NULL;
    }
    return g;
}

kova_tpc_group_t* kova_tpc_current_group(void) {
    return current ? current->group : NULL;
}

// Each Watch embeds one link. Its shard gate protects the watch, and the
// bucket gate protects the link until the shard is locked or the lookup
// retries. Never block on a shard while holding a bucket (drop takes both).
typedef struct fd_link {
    struct fd_link* next;
    void* shard;
    keel_os_mutex_t* gate;
    int64_t fd;
} fd_link_t;
_Static_assert(sizeof(fd_link_t) == 4 * sizeof(uintptr_t), "Watch.owner_link ABI");

typedef struct {
    keel_wait_gate_t gate;
    fd_link_t* head;
} fd_bucket_t;

static fd_bucket_t* fd_bucket(int64_t fd) {
    static fd_bucket_t buckets[1024];
    return &buckets[((uint64_t)fd ^ ((uint64_t)fd >> 10)) % 1024];
}

void kova_tpc_watch_link(void* storage, void* shard, keel_os_mutex_t* gate, int64_t fd) {
    fd_link_t* link = storage;
    fd_bucket_t* bucket = fd_bucket(fd);
    keel_wait_gate_lock(&bucket->gate);
    *link = (fd_link_t){bucket->head, shard, gate, fd};
    bucket->head = link;
    keel_wait_gate_unlock(&bucket->gate);
}

void kova_tpc_watch_unlink(void* storage) {
    fd_link_t* link = storage;
    fd_bucket_t* bucket = fd_bucket(link->fd);
    keel_wait_gate_lock(&bucket->gate);
    fd_link_t** cursor = &bucket->head;
    while (*cursor != link) cursor = &(*cursor)->next;
    *cursor = link->next;
    keel_wait_gate_unlock(&bucket->gate);
}

void* kova_tpc_lock_watch_owner(int64_t fd, void* except) {
    fd_bucket_t* bucket = fd_bucket(fd);
    for (;;) {
        keel_wait_gate_lock(&bucket->gate);
        fd_link_t* link = bucket->head;
        while (link && (link->fd != fd || link->shard == except)) link = link->next;
        void* owner = NULL;
        if (link) {
#ifdef _WIN32
            if (TryEnterCriticalSection(link->gate)) owner = link->shard;
#else
            if (pthread_mutex_trylock(keel_os_mutex_native(link->gate)) == 0) owner = link->shard;
#endif
        }
        bool retry = link && !owner;
        keel_wait_gate_unlock(&bucket->gate);
        if (!retry) return owner;
        keel_wait_spin_yield();
    }
}

typedef struct scope_state scope_state_t;

struct scope_state {
    keel_os_mutex_t gate;
    keel_os_cond_t changed;
    int64_t scope;
    uint32_t capacity;
    uint32_t active;
    uint32_t registrations;
    uint64_t admitted;
    uint64_t rejected;
    uint64_t completed;
    bool closed;
    bool canceled;
    atomic_bool admission_sealed;
    _Atomic uint32_t inflight_spawns;
    kova_tpc_group_t* owner_group;
    keel_sched_tpc_t* owner_shard;
    uint32_t owner_shard_index;
    uint32_t owner_shard_id;
};

#define TPC_SCOPE_SLOT_BITS 10u
#define TPC_SCOPE_SLOT_COUNT (1u << TPC_SCOPE_SLOT_BITS)
#define TPC_SCOPE_SLOT_MASK (TPC_SCOPE_SLOT_COUNT - 1u)
#define TPC_SCOPE_MAX_GENERATION ((UINT64_C(1) << (64u - TPC_SCOPE_SLOT_BITS)) - 1u)

typedef struct {
    scope_state_t* scope;
    uint64_t key;
    _Atomic uint32_t refs;
} scope_slot_t;

static scope_slot_t scope_slots[TPC_SCOPE_SLOT_COUNT];
static atomic_flag scope_table_gate = ATOMIC_FLAG_INIT;
static uint64_t scope_next_generation = 1;

static void scope_table_lock(void) {
    unsigned spins = 0;
    while (atomic_flag_test_and_set_explicit(&scope_table_gate, memory_order_acquire)) {
        if (spins++ < 64) keel_wait_spin_pause();
        else {
            keel_wait_spin_yield();
            spins = 0;
        }
    }
}

static void scope_table_unlock(void) {
    atomic_flag_clear_explicit(&scope_table_gate, memory_order_release);
}

static scope_state_t* scope_acquire(kova_tpc_scope_t handle, uint32_t* slot_out) {
    uint32_t slot = (uint32_t)(handle & TPC_SCOPE_SLOT_MASK);
    uint64_t generation = handle >> TPC_SCOPE_SLOT_BITS;
    if (!generation || slot >= TPC_SCOPE_SLOT_COUNT) return NULL;
    scope_table_lock();
    scope_slot_t* entry = &scope_slots[slot];
    scope_state_t* scope = entry->key == handle ? entry->scope : NULL;
    if (scope) {
        atomic_fetch_add_explicit(&entry->refs, 1, memory_order_relaxed);
        if (slot_out) *slot_out = slot;
    }
    scope_table_unlock();
    return scope;
}

static bool scope_start_destroy(kova_tpc_scope_t handle, uint32_t* slot_out,
                                scope_state_t** scope_out) {
    uint32_t slot = (uint32_t)(handle & TPC_SCOPE_SLOT_MASK);
    uint64_t generation = handle >> TPC_SCOPE_SLOT_BITS;
    if (!generation || slot >= TPC_SCOPE_SLOT_COUNT) return false;
    scope_table_lock();
    scope_slot_t* entry = &scope_slots[slot];
    scope_state_t* scope = entry->key == handle ? entry->scope : NULL;
    if (scope) {
        entry->key = 0;
        atomic_fetch_add_explicit(&entry->refs, 1, memory_order_relaxed);
        *slot_out = slot;
        *scope_out = scope;
    }
    scope_table_unlock();
    return scope != NULL;
}

static kova_tpc_scope_t scope_publish(scope_state_t* scope) {
    uint32_t slot = TPC_SCOPE_SLOT_COUNT;
    uint64_t handle = 0;
    scope_table_lock();
    for (uint32_t i = 0; i < TPC_SCOPE_SLOT_COUNT; ++i) {
        if (!scope_slots[i].scope) {
            slot = i;
            break;
        }
    }
    if (slot < TPC_SCOPE_SLOT_COUNT && scope_next_generation != 0 &&
        scope_next_generation <= TPC_SCOPE_MAX_GENERATION) {
        uint64_t generation = scope_next_generation;
        scope_next_generation =
            generation == TPC_SCOPE_MAX_GENERATION ? 0 : generation + 1;
        handle = (generation << TPC_SCOPE_SLOT_BITS) | slot;
        atomic_store_explicit(&scope_slots[slot].refs, 0, memory_order_relaxed);
        scope_slots[slot].scope = scope;
        scope_slots[slot].key = handle;
    }
    scope_table_unlock();
    return handle;
}

static void scope_retain(uint32_t slot) {
    atomic_fetch_add_explicit(&scope_slots[slot].refs, 1, memory_order_relaxed);
}

static void scope_release(uint32_t slot) {
    atomic_fetch_sub_explicit(&scope_slots[slot].refs, 1, memory_order_acq_rel);
}

static void scope_wait_refs_drained(uint32_t slot) {
    while (atomic_load_explicit(&scope_slots[slot].refs, memory_order_acquire) != 1) {
        keel_wait_spin_yield();
    }
}

static void scope_unpublish(uint32_t slot) {
    scope_table_lock();
    scope_slots[slot].scope = NULL;
    scope_slots[slot].key = 0;
    atomic_store_explicit(&scope_slots[slot].refs, 0, memory_order_relaxed);
    scope_table_unlock();
}

typedef struct {
    scope_state_t* scope;
    uint32_t slot;
    kova_tpc_scope_task_fn run;
    void* arg;
} scope_child_t;

static void scope_release_child(scope_state_t* scope, bool completed) {
    keel_os_mutex_lock(&scope->gate);
    if (scope->active) --scope->active;
    if (scope->registrations) --scope->registrations;
    if (completed) ++scope->completed;
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
}

static int scope_child_entry(keel_cancel_state_t* cancel, void* arg, int64_t* result) {
    scope_child_t* child = arg;
    scope_state_t* scope = child->scope;
    uint32_t slot = child->slot;
    kova_tpc_scope_task_fn run = child->run;
    void* run_arg = child->arg;
    free(child);
    int status = run(cancel, run_arg, result);
    scope_release_child(scope, true);
    scope_release(slot);
    return status;
}

static bool scope_current_owner(void) {
    return current && current->group && current->manager;
}

static bool scope_caller_is_owner(const scope_state_t* scope) {
    return scope->owner_group && current && current->group == scope->owner_group &&
           current == scope->owner_shard && current->id == scope->owner_shard_index &&
           (uint32_t)kova_tpc_current_id() == scope->owner_shard_id;
}

static void scope_wait_drained_locked(scope_state_t* scope, bool wait_registrations) {
    while (atomic_load(&scope->inflight_spawns) != 0 ||
           (wait_registrations && scope->registrations != 0)) {
        keel_os_cond_wait(&scope->changed, &scope->gate, 0);
    }
}

kova_tpc_scope_t kova_tpc_scope_create(uint32_t capacity, int64_t deadline_ns) {
    if (!scope_current_owner() || !capacity || deadline_ns < 0) return 0;
    scope_state_t* scope = calloc(1, sizeof(*scope));
    if (!scope) return 0;
    if (!keel_os_mutex_init(&scope->gate)) {
        free(scope);
        return 0;
    }
    if (!keel_os_cond_init(&scope->changed)) {
        keel_os_mutex_destroy(&scope->gate);
        free(scope);
        return 0;
    }
    atomic_init(&scope->admission_sealed, false);
    atomic_init(&scope->inflight_spawns, 0);
    scope->owner_group = current->group;
    scope->owner_shard = current;
    scope->owner_shard_index = current->id;
    scope->owner_shard_id = current->id;
    scope->capacity = capacity;
    scope->scope = keel_vthread_scope_create(current->manager, deadline_ns);
    if (!scope->scope) {
        keel_os_cond_destroy(&scope->changed);
        keel_os_mutex_destroy(&scope->gate);
        free(scope);
        return 0;
    }
    kova_tpc_scope_t handle = scope_publish(scope);
    if (!handle) {
        keel_vthread_scope_destroy(scope->scope);
        keel_os_cond_destroy(&scope->changed);
        keel_os_mutex_destroy(&scope->gate);
        free(scope);
    }
    return handle;
}

uint32_t kova_tpc_scope_capacity(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    uint32_t capacity = scope->capacity;
    scope_release(slot);
    return capacity;
}

int32_t kova_tpc_scope_spawn(kova_tpc_scope_t handle, kova_tpc_scope_task_fn run,
                             void* arg) {
    if (!run) return KEEL_SPAWN_SHUTTING_DOWN;
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return KEEL_SPAWN_SHUTTING_DOWN;
    atomic_fetch_add(&scope->inflight_spawns, 1);

    if (atomic_load(&scope->admission_sealed)) {
        keel_os_mutex_lock(&scope->gate);
        ++scope->rejected;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (!scope_caller_is_owner(scope)) {
        keel_os_mutex_lock(&scope->gate);
        ++scope->rejected;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return KOVA_TPC_SCOPE_WRONG_SHARD;
    }

    keel_os_mutex_lock(&scope->gate);
    if (scope->closed || atomic_load(&scope->admission_sealed)) {
        ++scope->rejected;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return KEEL_SPAWN_SHUTTING_DOWN;
    }
    if (scope->active >= scope->capacity) {
        ++scope->rejected;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return KEEL_SPAWN_OVERLOADED;
    }
    ++scope->active;
    ++scope->registrations;
    keel_os_mutex_unlock(&scope->gate);

    scope_child_t* child = malloc(sizeof(*child));
    if (!child) {
        keel_os_mutex_lock(&scope->gate);
        if (scope->active) --scope->active;
        if (scope->registrations) --scope->registrations;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return KEEL_SPAWN_OVERLOADED;
    }
    *child = (scope_child_t){scope, slot, run, arg};
    scope_retain(slot);
    keel_vscope_t* vscope = (keel_vscope_t*)(uintptr_t)scope->scope;
    int32_t status = (int32_t)keel_vscope_spawn(vscope, scope_child_entry, child);
    if (status != KEEL_SPAWN_OK) {
        free(child);
        scope_release(slot);
        keel_os_mutex_lock(&scope->gate);
        if (scope->active) --scope->active;
        if (scope->registrations) --scope->registrations;
        if (!scope->closed) ++scope->rejected;
        atomic_fetch_sub(&scope->inflight_spawns, 1);
        keel_os_cond_broadcast(&scope->changed);
        keel_os_mutex_unlock(&scope->gate);
        scope_release(slot);
        return status;
    }
    keel_os_mutex_lock(&scope->gate);
    ++scope->admitted;
    atomic_fetch_sub(&scope->inflight_spawns, 1);
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return KEEL_SPAWN_OK;
}

bool kova_tpc_scope_close(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return false;
    atomic_store(&scope->admission_sealed, true);
    keel_os_mutex_lock(&scope->gate);
    scope->closed = true;
    int64_t vscope = scope->scope;
    bool drained = atomic_load(&scope->inflight_spawns) == 0 && scope->registrations == 0;
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    bool result = vscope && drained && keel_vthread_scope_poll(vscope);
    scope_release(slot);
    return result;
}

static void scope_state_cancel(scope_state_t* scope) {
    atomic_store(&scope->admission_sealed, true);
    keel_os_mutex_lock(&scope->gate);
    scope->canceled = true;
    int64_t handle = scope->scope;
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    if (handle) keel_vthread_scope_cancel(handle);
}

void kova_tpc_scope_cancel(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return;
    scope_state_cancel(scope);
    scope_release(slot);
}

static int32_t scope_state_join(scope_state_t* scope) {
    atomic_store(&scope->admission_sealed, true);
    keel_os_mutex_lock(&scope->gate);
    scope->closed = true;
    int64_t handle = scope->scope;
    scope_wait_drained_locked(scope, false);
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    int32_t status = handle ? (int32_t)keel_vthread_scope_join(handle) : -1;
    keel_os_mutex_lock(&scope->gate);
    scope_wait_drained_locked(scope, true);
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    return status;
}

int32_t kova_tpc_scope_join(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return -1;
    int32_t status = scope_state_join(scope);
    scope_release(slot);
    return status;
}

int32_t kova_tpc_scope_destroy(kova_tpc_scope_t handle) {
    if (!handle) return 0;
    uint32_t slot = 0;
    scope_state_t* scope = NULL;
    if (!scope_start_destroy(handle, &slot, &scope)) return -1;
    scope_state_cancel(scope);
    int32_t status = scope_state_join(scope);
    keel_os_mutex_lock(&scope->gate);
    scope_wait_drained_locked(scope, true);
    uint32_t remaining = scope->registrations;
    int64_t vscope = scope->scope;
    scope->scope = 0;
    keel_os_cond_broadcast(&scope->changed);
    keel_os_mutex_unlock(&scope->gate);
    scope_wait_refs_drained(slot);
    if (vscope) keel_vthread_scope_destroy(vscope);
    keel_os_cond_destroy(&scope->changed);
    keel_os_mutex_destroy(&scope->gate);
    scope_unpublish(slot);
    free(scope);
    if (remaining) return -1;
    return status == -1 ? 0 : status;
}

uint32_t kova_tpc_scope_active(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    keel_os_mutex_lock(&scope->gate);
    uint32_t active = scope->active;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return active;
}

uint32_t kova_tpc_scope_registrations(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    keel_os_mutex_lock(&scope->gate);
    uint32_t registrations = scope->registrations;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return registrations;
}

uint64_t kova_tpc_scope_admitted(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    keel_os_mutex_lock(&scope->gate);
    uint64_t admitted = scope->admitted;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return admitted;
}

uint64_t kova_tpc_scope_rejected(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    keel_os_mutex_lock(&scope->gate);
    uint64_t rejected = scope->rejected;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return rejected;
}

uint64_t kova_tpc_scope_completed(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return 0;
    keel_os_mutex_lock(&scope->gate);
    uint64_t completed = scope->completed;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return completed;
}

bool kova_tpc_scope_is_closed(kova_tpc_scope_t handle) {
    uint32_t slot = 0;
    scope_state_t* scope = scope_acquire(handle, &slot);
    if (!scope) return true;
    keel_os_mutex_lock(&scope->gate);
    bool closed = scope->closed;
    keel_os_mutex_unlock(&scope->gate);
    scope_release(slot);
    return closed;
}
