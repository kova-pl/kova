#include "rt_sched_mail.h"
#include "rt_sched_credit.h"
#include "rt_sched_idle.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d %s\n", __LINE__, #x); abort(); } } while (0)

enum { N = 3, PRODUCERS = 4, BATCH = 512 };
typedef struct {
    ready_sched_t sched;
    ws_worker_t w[N];
} pool_t;

static void init(pool_t* p) {
    p->sched.num_workers = N;
    p->sched.workers = p->w;
    for (unsigned i = 0; i < N; ++i) {
        p->w[i].sched = &p->sched;
        p->w[i].index = i;
        CHECK(kova_sched_mail_init(p->w+i));
        CHECK(kova_sched_idle_init(p->w+i));
    }
}

static void close_pool(pool_t* p) {
    for (unsigned i = 0; i < N; ++i) {
        CHECK(!p->w[i].completion_inbox.depth);
        kova_sched_mail_destroy(p->w+i);
        kova_sched_idle_destroy(p->w+i);
    }
}

static uint32_t choose(void* ctx, const keel_sched_submit_view_t* view) {
    (void)ctx;
    (void)view;
    return 1;
}
static const keel_sched_policy_t policy = {.choose_target = choose};

static void gap(pool_t* p) {
    p->sched.policy = &policy;
    ws_worker_t* w = p->w+1;
    kova_completion_inbox_t* q = &w->completion_inbox;
    keel_sl_task_layout_t first = {0}, second = {0};
    uintptr_t link = (uintptr_t)&first.mail_next;
    ++q->depth;
    ++q->published;
    uintptr_t prev = atomic_exchange(&q->incoming, link);
    uint32_t epoch = kova_sched_idle_prepare(w);
    CHECK(kova_completion_route(&p->sched, &second));
    CHECK(w->idle->word != epoch);
    kova_sched_idle_cancel(w);
    CHECK(!kova_completion_drain(w));
    CHECK(q->depth == 2 && !q->pending && !q->consumed);
    /* Resume the paused publisher. Only its release link closes the gap. */
    kova_mail_link(prev, link);
    atomic_store(&q->pending, 1);
    while (q->depth) CHECK(kova_completion_drain(w));
    CHECK(kova_sched_mail_try_pop(w, KEEL_MAIL_STEALABLE) == &first);
    CHECK(kova_sched_mail_try_pop(w, KEEL_MAIL_STEALABLE) == &second);
}

typedef struct {
    ready_sched_t* sched;
    keel_sl_task_layout_t* items;
    unsigned base;
} producer_t;

static void publish(void* arg) {
    producer_t* p = arg;
    for (unsigned i = 0; i < BATCH; ++i) {
        p->items[i].arg = i + p->base;
        CHECK(kova_completion_route(p->sched, &p->items[i]));
    }
}

static void concurrent(pool_t* p) {
    p->sched.policy = &policy;
    ws_worker_t* w = p->w+1;
    keel_sl_task_layout_t* items = calloc(PRODUCERS*BATCH, sizeof(*items));
    CHECK(items);
    producer_t args[PRODUCERS];
    keel_os_thread_t threads[PRODUCERS];
    for (unsigned i = 0; i < PRODUCERS; ++i) {
        args[i] = (producer_t){&p->sched, items + i*BATCH, i*BATCH};
        CHECK(keel_os_thread_start(&threads[i], publish, args+i));
    }
    size_t n = 0;
    while (n < PRODUCERS*BATCH) {
        size_t batch = kova_completion_drain(w);
        CHECK(batch <= 32);
        n += batch;
        if (!batch) keel_wait_spin_yield();
    }
    for (unsigned i = 0; i < PRODUCERS; ++i) keel_os_thread_join(threads[i]);
    CHECK(w->completion_inbox.consumed == n+2 && w->completion_inbox.published == n+2);
    unsigned next[PRODUCERS] = {0};
    for (unsigned i = 0; i < n; ++i) {
        keel_sl_task_layout_t* task = kova_sched_mail_try_pop(w, KEEL_MAIL_STEALABLE);
        CHECK(task && task->arg < n && task == items+task->arg);
        CHECK(next[task->arg/BATCH]++ == task->arg%BATCH);
    }
    CHECK(!kova_mail_depth(w, KEEL_MAIL_STEALABLE));
    free(items);
    p->sched.policy = NULL;
}

/* Depth includes publishers still between exchange and link. Exercise the
 * drain budget only after every publication in this batch has completed. */
static void budget_rearm(pool_t* p) {
    p->sched.policy = &policy;
    ws_worker_t* w = p->w+1;
    keel_sl_task_layout_t items[COMPLETION_DRAIN_MAX + 1] = {0};
    for (unsigned i = 0; i <= COMPLETION_DRAIN_MAX; ++i)
        CHECK(kova_completion_route(&p->sched, items+i));
    size_t n = kova_completion_drain(w);
    CHECK(n && n <= COMPLETION_DRAIN_MAX && w->completion_inbox.pending);
    while (w->completion_inbox.depth) CHECK(kova_completion_drain(w));
    for (unsigned i = 0; i <= COMPLETION_DRAIN_MAX; ++i)
        CHECK(kova_sched_mail_try_pop(w, KEEL_MAIL_STEALABLE) == items+i);
    p->sched.policy = NULL;
}

static void reroute_rearms_source(pool_t* p) {
    kova_resource_group_t g = {.generation = 1, .weight = 1024, .max_parallelism = N,
        .cpu_rate_ns = UINT64_MAX, .worker_count = N, .refs = 1};
    kova_group_shared_t shared;
    CHECK(kova_credit_init(&g, &shared, 0));
    _Alignas(64) unsigned char bytes[1024] = {0};
    keel_sl_task_layout_t* first = (void*)bytes;
    keel_sl_task_layout_t second = {0};
    kova_task_sched_sidecar_t hot = {.group = &g, .last_worker = 2};
    void* slot = &hot;
    memcpy(bytes + 256 + 736, &slot, sizeof(slot));
    first->sched_flags = KOVA_SCHED_SIDECAR;
    p->sched.policy = &policy;
    CHECK(kova_completion_route(&p->sched, first));
    CHECK(kova_completion_route(&p->sched, &second));
    p->sched.policy = NULL;
    g.weight = 0; /* Force ingest rejection, then retry on last_worker. */
    CHECK(kova_completion_drain(p->w+1) == 1);
    CHECK(p->w[1].completion_inbox.pending && p->w[1].completion_inbox.depth == 1);
    CHECK(kova_completion_drain(p->w+1) == 1);
    CHECK(kova_sched_mail_try_pop(p->w+1, KEEL_MAIL_STEALABLE) == &second);
    g.weight = 1024;
    CHECK(kova_completion_drain(p->w+2) == 1);
    kova_run_lease_t lease;
    CHECK(kova_fair_take(p->w+2, 1, &lease) == sl_item(first));
    kova_fair_finish(p->w+2, &lease, 2, 1);
    kova_credit_destroy(&g);
}

static void directed(pool_t* p) {
    kova_resource_group_t g = {.generation = 1, .weight = 1024, .max_parallelism = N,
        .cpu_rate_ns = UINT64_MAX, .worker_count = N, .refs = 1};
    kova_group_shared_t shared;
    CHECK(kova_credit_init(&g, &shared, 0));
    _Alignas(64) unsigned char bytes[1024] = {0};
    keel_sl_task_layout_t* task = (void*)bytes;
    kova_task_sched_sidecar_t hot = {.group = &g, .slot_generation = 7, .home_worker = 0,
                                    .last_worker = 2, .ready_since_ns = 12};
    void* slot = &hot;
    memcpy(bytes + 256 + 736, &slot, sizeof(slot));
    task->sched_flags = KOVA_SCHED_SIDECAR;
    for (unsigned i = 0; i < 5; ++i) {
        if (i == 1) hot.last_worker = KOVA_WORKER_INVALID;
        if (i == 2) p->sched.policy = &policy;
        if (i == 3) task->run.pin = (uintptr_t)&p->w[2];
        if (i == 4) {
            p->sched.policy = NULL;
            task->run.pin = 0;
            p->w[2].completion_inbox.depth = 64;
        }
        CHECK(kova_completion_route(&p->sched, task));
        CHECK(hot.flags == KOVA_QUEUE_COMPLETION_INBOX);
        unsigned dest = i == 1 ? 0 : i == 2 ? 1 : 2;
        if (i == 4) {
            p->w[2].completion_inbox.depth = 0;
            dest = p->w[0].completion_inbox.depth ? 0 : 1;
            CHECK(p->w[dest].completion_inbox.spill_count == 1);
        }
        ws_worker_t* w = p->w + dest;
        CHECK(kova_completion_drain(w) == 1 && hot.flags == KOVA_QUEUE_GROUP);
        kova_run_lease_t lease;
        if (i == 3) CHECK(!kova_fair_take(p->w, 100, &lease));
        CHECK(kova_fair_take(w, 100, &lease) == sl_item(task));
        CHECK(hot.last_worker == dest && hot.flags == KOVA_QUEUE_DISPATCH_LEASED);
        kova_fair_finish(w, &lease, 200, 100);
        CHECK(!hot.flags && hot.ready_since_ns == 12);
    }
    CHECK(g.refs == 1);
    kova_credit_destroy(&g);
}

extern kova_resource_group_t* kova_rg_get(uint64_t, uint64_t);
extern void kova_rg_put(uint64_t, uint64_t);
extern kova_task_sched_sidecar_t* kova_slot_bind(kova_resource_group_t*, void**, uint16_t);
extern bool kova_slot_unbind(void**, uint64_t);

static void registered_group(pool_t* p) {
    kova_resource_group_config_t config = {
        .weight = 1024, .max_parallelism = N, .cpu_rate_ns = UINT64_MAX,
        .deadline_rate_ns = UINT64_MAX
    };
    kova_resource_group_handle_t h;
    CHECK(!kova_rg_create(&p->sched, 0, 0, &config, &h));
    kova_resource_group_t* group = kova_rg_get(h.id, h.generation);
    CHECK(group && group->ledger);
    _Alignas(64) unsigned char bytes[1024] = {0};
    keel_sl_task_layout_t* task = (void*)bytes;
    void* slot = NULL;
    kova_task_sched_sidecar_t* hot = kova_slot_bind(group, &slot, 1);
    CHECK(hot);
    memcpy(bytes + 256 + 736, &slot, sizeof(slot));
    task->sched_flags = KOVA_SCHED_SIDECAR;
    task->sched_deadline_ns = 100;
    CHECK(kova_completion_route(&p->sched, task));
    CHECK(!kova_slot_unbind(&slot, hot->slot_generation));
    CHECK(kova_completion_drain(p->w+1) == 1);
    kova_run_lease_t lease;
    CHECK(kova_fair_take(p->w, 1, &lease) == sl_item(task));
    CHECK(hot->group == group && hot->last_worker == 0 && !kova_slot_unbind(&slot, hot->slot_generation));
    kova_fair_finish(p->w, &lease, 1001, 1000);
    CHECK(kova_slot_unbind(&slot, hot->slot_generation));
    kova_rg_put(h.id, h.generation);
    CHECK(!kova_rg_close(h.id, h.generation));
    kova_rg_release(h.id, h.generation);
}

static bool promote(ws_worker_t* w, kova_tw_entry_t* entry) {
    CHECK(entry->state == KOVA_TW_STATE_ARMED);
    ++w->precise.promoted;
    return true;
}

static void unexpected(kova_tw_entry_t* entry, void* arg) {
    (void)entry;
    (void)arg;
    abort();
}

static void promotion(void* arg) {
    ws_worker_t* w = kova_sched_active_worker();
    CHECK(w && w->timer_wheel);
    kova_timer_hooks_t* hooks = kova_worker_timer_hooks(w);
    hooks->promote = promote;
    uint64_t now = keel_monotonic_now_ns();
    kova_tw_entry_t entry = {.on_fire = unexpected, .on_reclaim = unexpected};
    kova_timer_wheel_insert_owner(w->timer_wheel, &entry, now, now);
    CHECK(!kova_timer_wheel_tick(w->timer_wheel, now));
    CHECK(w->precise.promoted == 1);
    hooks->promote = NULL;
    *(bool*)arg = true;
}

typedef struct {
    _Atomic(ws_worker_t*) blocked;
    atomic_bool done;
    uint64_t limit;
} rescue_t;

static uint32_t blocked_target(void* ctx, const keel_sched_submit_view_t* view) {
    rescue_t* r = ctx;
    ws_worker_t* owner = atomic_load(&r->blocked);
    return owner ? owner->index : view->default_target;
}

static void block_native(void* arg) {
    rescue_t* r = arg;
    atomic_store(&r->blocked, kova_sched_active_worker());
    while (!atomic_load(&r->done)) {
        CHECK(keel_monotonic_now_ns() < r->limit);
        keel_wait_spin_yield();
    }
}

static void rescue_poll(void* arg) {
    keel_sl_task_layout_t* task = arg;
    rescue_t* r = (void*)task->arg;
    CHECK(atomic_load(&r->blocked) != kova_sched_active_worker());
    CHECK(!atomic_exchange(&r->done, true));
}

static void rescue_blocked_worker(void) {
    rescue_t r = {.limit = keel_monotonic_now_ns() + 5000000000ULL};
    keel_sched_policy_t route = {.abi_version = KEEL_SCHED_POLICY_ABI_VERSION,
        .struct_size = sizeof(route), .context = &r, .choose_target = blocked_target};
    keel_sched_options_t options = {.policy = &route};
    keel_ws_sched_t* ws = kova_ws_create_with_options(2, 8, &options);
    CHECK(ws);
    ws->ready.poll = rescue_poll;
    CHECK(keel_ws_sched_spawn(ws, block_native, &r) == KEEL_SPAWN_OK);
    ws_worker_t* owner;
    while (!(owner = atomic_load(&r.blocked)))
        CHECK(keel_monotonic_now_ns() < r.limit);
    ws_worker_t* peer = &ws->ready.workers[1-owner->index];
    while (!atomic_load(&peer->sleeping)) CHECK(keel_monotonic_now_ns() < r.limit);
    keel_sl_task_layout_t task = {.arg = (uintptr_t)&r};
    CHECK(kova_completion_route(&ws->ready, &task));
    CHECK(keel_ws_sched_wait_idle(ws, r.limit) && r.done);
    CHECK(owner->completion_inbox.published == 1 && owner->completion_inbox.consumed == 1);
    keel_ws_sched_destroy(ws);
}

int main(void) {
    rescue_blocked_worker();
    bool promoted = false;
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 1);
    CHECK(ws && keel_ws_sched_spawn(ws, promotion, &promoted) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(ws, 0) && promoted);
    keel_ws_sched_destroy(ws);
    pool_t p = {0};
    init(&p);
    gap(&p);
    concurrent(&p);
    budget_rearm(&p);
    reroute_rearms_source(&p);
    directed(&p);
    registered_group(&p);
    p.w->precise.next_ns = 150;
    CHECK(kova_worker_deadline(p.w, 100, 200) == 150);
    CHECK(kova_worker_deadline(p.w, 100, 125) == 125);
    p.sched.stopped = true;
    keel_sl_task_layout_t task = {0};
    CHECK(!kova_completion_route(&p.sched, &task));
    close_pool(&p);
}
