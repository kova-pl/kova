#include "rt_sched_precise.h"
#include "rt_sched_internal.h"
#include "rt_sched_credit.h"
#include "rt_sched_mail.h"
#include <stdio.h>
#include <string.h>
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "line %d %s\n", __LINE__, #x); abort(); } } while (0)

enum { COUNT = 513 };
typedef struct {
    ws_worker_t* w;
    keel_sl_task_layout_t* tasks;
} publisher_t;

static void publish(void* arg) {
    publisher_t* p = arg;
    for (int i = 0; i < COUNT; ++i) {
        p->tasks[i].sched_deadline_ns = COUNT - i;
        CHECK(kova_sched_edf_enqueue(p->w, p->tasks + i));
    }
}

typedef struct {
    ws_worker_t* worker;
    keel_sl_task_layout_t task;
    atomic_uint* started;
    bool admitted;
} admission_tester_t;

static void admit_deadline(void* arg) {
    admission_tester_t* a = arg;
    ++*a->started;
    while (*a->started != 4) keel_wait_spin_yield();
    a->admitted = kova_sched_edf_admit(a->worker, &a->task);
}

static void admission_cap(void) {
    ready_sched_t sched = {.num_workers = 2};
    ws_worker_t w[] = {{.sched = &sched}, {.sched = &sched, .index = 1}};
    sched.admission.slots.lanes[KEEL_ADMISSION_NORMAL].limit = 2;
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.flags = 1}));
    atomic_uint started = 0;
    admission_tester_t a[4] = {0};
    keel_os_thread_t threads[4];
    for (unsigned i = 0; i < 4; ++i) {
        a[i].worker = w;
        a[i].started = &started;
        a[i].task.sched_deadline_ns = 1;
        CHECK(keel_os_thread_start(&threads[i], admit_deadline, a+i));
    }
    keel_sl_task_layout_t* won[4], *lost[4];
    unsigned n = 0, m = 0;
    for (unsigned i = 0; i < 4; ++i) {
        keel_os_thread_join(threads[i]);
        if (a[i].admitted) won[n++] = &a[i].task;
        else lost[m++] = &a[i].task;
    }
    CHECK(n == 2 && m == 2);
    CHECK(kova_sched_edf_admit(w, won[0])); /* An update retains its slot. */
    CHECK(kova_sched_edf_enqueue(w, won[0]));
    CHECK(!kova_sched_edf_admit(w, lost[0]));
    CHECK(kova_sched_edf_enqueue(w+1, won[1])); /* Transfer releases home. */
    CHECK(kova_sched_edf_admit(w, lost[0]));
    CHECK(!kova_sched_edf_admit(w, lost[1]));
    CHECK(kova_sched_edf_remove(w, lost[0]));
    CHECK(kova_sched_edf_admit(w, lost[1]));
    CHECK(kova_sched_edf_admit(w+1, lost[0]));
    CHECK(kova_sched_edf_enqueue(w+1, lost[1])); /* Full target uses home. */
    CHECK(kova_sched_edf_remove(w+1, lost[0]));
    CHECK(kova_sched_edf_try_steal(w+1) == won[1]);
    /* A previously admitted wake may overflow the full heap. Even after
     * one heap pop both slots are occupied, so new demand must fail. */
    keel_sl_task_layout_t wake = {.sched_deadline_ns = 2};
    CHECK(kova_sched_edf_enqueue(w, &wake));
    CHECK(kova_sched_edf_try_steal(w) == won[0]);
    CHECK(!kova_sched_edf_admit(w, lost[0]));
    CHECK(kova_sched_edf_try_steal(w) == lost[1]);
    CHECK(kova_sched_edf_admit(w, lost[0]));
    CHECK(kova_sched_edf_enqueue(w, lost[0]));
    CHECK(!kova_sched_edf_admit(w, won[0]));
    CHECK(kova_sched_edf_remove(w, &wake));
    CHECK(kova_sched_edf_try_steal(w) == lost[0]);
    CHECK(kova_sched_edf_admit(w, won[0]));
    CHECK(kova_sched_edf_admit(w, won[1]));
    CHECK(kova_sched_edf_cancel(&sched, won[0]));
    CHECK(kova_sched_edf_cancel(&sched, won[1]));
    kova_sched_policy_destroy(&sched);
}

static void growth(void) {
    ready_sched_t sched = {.num_workers = 1};
    ws_worker_t worker = {.sched = &sched};
    CHECK(kova_sched_policy_init(&sched, &(keel_sched_options_t){.flags = 1}));
    publisher_t args[4];
    keel_os_thread_t threads[4];
    for (int i = 0; i < 4; ++i) {
        args[i] = (publisher_t){&worker, calloc(COUNT, sizeof(keel_sl_task_layout_t))};
        CHECK(args[i].tasks && keel_os_thread_start(&threads[i], publish, args + i));
    }
    for (int i = 0; i < 4; ++i) keel_os_thread_join(threads[i]);
    for (int i = 0; i < COUNT * 4; ++i) {
        keel_sl_task_layout_t* task = kova_sched_edf_try_steal(&worker);
        CHECK(task && task->sched_deadline_ns == (unsigned)i / 4 + 1);
    }
    CHECK(!kova_sched_edf_try_steal(&worker));
    for (int i = 0; i < 4; ++i) free(args[i].tasks);
    kova_sched_policy_destroy(&sched);
}

typedef struct {
    ready_sched_t sched;
    ws_worker_t w[3];
    kova_resource_group_t g[4];
    kova_group_shared_t shared[4];
} fixture_t;

static void setup(fixture_t* f) {
    f->sched.num_workers = 3;
    f->sched.workers = f->w;
    for (unsigned i = 0; i < 3; ++i) {
        f->w[i].sched = &f->sched;
        f->w[i].index = i;
        CHECK(kova_sched_mail_init(f->w+i));
    }
    for (unsigned i = 0; i < 4; ++i) {
        f->g[i] = (kova_resource_group_t){
            .parent = i ? f->g + (i == 3) : NULL, .id = i+1, .generation = 1,
            .weight = i == 2 ? 2048 : 1024, .max_parallelism = 3, .refs = 1,
            .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX
        };
        CHECK(kova_credit_init(f->g+i, f->shared+i, 0));
    }
}

static void teardown(fixture_t* f) {
    for (int i = 0; i < 3; ++i) kova_sched_mail_destroy(f->w+i);
    for (int i = 3; i >= 0; --i) {
        CHECK(f->g[i].refs == 1 && !f->shared[i].active_running);
        kova_credit_destroy(f->g+i);
    }
}

#ifdef KOVA_RT_TEST_HOOKS
static void remote_due(ws_worker_t* w, uint64_t now) {
    CHECK(now && w->precise.next_ns == 1);
    w->precise.next_ns = UINT64_MAX;
}

static void idle_clocks(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t task = {.group = f.g};
    kova_run_lease_t lease;
    CHECK(kova_fair_ingest(f.w, &task, 1));
    CHECK(kova_fair_take(f.w, 1, &lease) == &task);
    kova_fair_finish(f.w, &lease, 2, 1);
    kova_worker_timer_hooks(f.w)->dispatch_due = remote_due;
    f.w->precise.next_ns = UINT64_MAX;
    kova_sched_clock_counts = (kova_sched_clock_counts_t){0};
    for (unsigned i = 0; i < 1024; ++i) {
        CHECK(kova_sched_test_tick_worker(f.w) == UINT64_MAX);
        CHECK(!kova_fair_pick_now(f.w, NULL));
        CHECK(!kova_worker_deadline(f.w, 0, 0));
    }
    CHECK(!kova_sched_clock_counts.wall && !kova_sched_clock_counts.cpu);
    f.w->precise.next_ns = 1;
    CHECK(kova_worker_deadline(f.w, 0, 0) == 1);
    CHECK(kova_sched_test_tick_worker(f.w) == UINT64_MAX);
    CHECK(f.w->precise.next_ns == UINT64_MAX && kova_sched_clock_counts.wall == 1);
    teardown(&f);
}
#endif

static void hierarchy(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t a = {.group = &f.g[3]}, b = {.group = &f.g[2]}, c = a;
    CHECK(kova_fair_ingest(f.w, &a, 1));
    CHECK(kova_fair_ingest(f.w, &c, 1));
    CHECK(kova_fair_ingest(f.w+1, &b, 1));
    kova_run_lease_t x, y;
    CHECK(kova_fair_take(f.w, 1, &x) == &a);
    CHECK(kova_fair_take(f.w+2, 1, &y) == &b);
    CHECK(f.shared[0].active_running == 2);
    kova_fair_finish(f.w, &x, 50001, 50000);
    kova_fair_finish(f.w+2, &y, 50001, 50000);
    CHECK(kova_fair_ingest(f.w+1, &b, 2));
    unsigned left = 0;
    for (unsigned i = 0; i < 300; ++i) {
        ready_task_t* t = kova_fair_take(f.w, 2+i, &x);
        CHECK(t == &b || t == &c);
        left += t == &c;
        kova_fair_finish(f.w, &x, 10002+i, 10000);
        CHECK(kova_fair_ingest(f.w+(t == &b), t, 3+i));
    }
    CHECK(left >= 97 && left <= 101);
    for (unsigned i = 0; i < 2; ++i) {
        CHECK(kova_fair_take(f.w, 400, &x));
        kova_fair_finish(f.w, &x, 401, 1);
    }
    a.owner_only = true;
    CHECK(kova_fair_ingest(f.w, &a, 1));
    CHECK(!kova_fair_take(f.w+1, 1, &x));
    CHECK(kova_fair_take(f.w, 1, &x) == &a);
    kova_fair_finish(f.w, &x, 2, 1);
    teardown(&f);
}

typedef struct {
    ws_worker_t* w;
    atomic_uint* start;
    atomic_uint* wins;
} thief_t;

static void steal(void* arg) {
    thief_t* t = arg;
    ++*t->start;
    while (*t->start != 2) keel_wait_spin_yield();
    kova_run_lease_t x;
    if (kova_fair_take(t->w, 1, &x)) {
        ++*t->wins;
        kova_fair_finish(t->w, &x, 2, 1);
    }
}

static void simultaneous(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t item = {.group = f.g};
    CHECK(kova_fair_ingest(f.w, &item, 1));
    atomic_uint start = 0, wins = 0;
    thief_t t[] = {{f.w+1, &start, &wins}, {f.w+2, &start, &wins}};
    keel_os_thread_t thread;
    CHECK(keel_os_thread_start(&thread, steal, t));
    steal(t+1);
    keel_os_thread_join(thread);
    CHECK(wins == 1 && f.shared[0].next_lease_id == 1 && item.group == f.g);
    teardown(&f);
}

typedef struct {
    keel_sl_task_layout_t task;
    unsigned char platform[1024 - sizeof(keel_sl_task_layout_t)];
    kova_task_sched_sidecar_t hot;
} managed_t;

static void init_task(managed_t* t, kova_resource_group_t* group, unsigned priority,
                      uint64_t deadline, bool cleanup) {
    t->hot = (kova_task_sched_sidecar_t){.group = group, .slot_generation = 1};
    t->task.sched_flags = KOVA_SCHED_SIDECAR;
    t->task.sched_priority = priority;
    t->task.sched_deadline_ns = deadline;
    t->task.run.destroying = cleanup;
    void* hot = &t->hot;
    memcpy((char*)t + 256 + 736, &hot, sizeof(hot));
}

typedef struct {
    managed_t first, next;
    uint64_t start;
    unsigned polls;
} chain_t;

static void nested_cleanup(void* arg) {
    (void)arg;
    CHECK(!kova_sched_stackless_lease());
}

static void chain_poll(void* arg) {
    keel_sl_task_layout_t* task = arg;
    chain_t* chain = (void*)task->arg;
    const kova_run_lease_t* lease = kova_sched_stackless_lease();
    CHECK(lease && lease->group);
    if (!chain->polls++) {
        CHECK(task == &chain->first.task);
        CHECK(kova_fair_ingest(kova_sched_active_worker(), sl_item(&chain->next.task), chain->start));
        return;
    }
    CHECK(task == &chain->next.task && lease->reserved_cpu_ns == 15000);
    uint64_t limit = lease->dispatch_limit_ns;
    CHECK(limit == chain->start + 20000);
    kova_sched_cleanup_scope(nested_cleanup, NULL);
    CHECK(kova_sched_stackless_lease() == lease && lease->dispatch_limit_ns == limit);
    keel_task_ctx_t ctx = {.sched_task_view = task};
    keel_task_ctx_t* prev = keel_sl_swap_ctx(&ctx);
    task->run.budget = 128;
    while (keel_monotonic_now_ns() < limit) keel_wait_spin_yield();
    kova_sched_consume_op();
    CHECK(kova_sl_poll_due(&ctx));
    keel_sl_swap_ctx(prev);
}

static void run_chain(void* arg) {
    chain_t* chain = arg;
    ws_worker_t* w = kova_sched_active_worker();
    bool stolen = false;
    chain->start = keel_monotonic_now_ns();
    CHECK(kova_fair_ingest(w, sl_item(&chain->first.task), chain->start));
    for (unsigned i = 0; i < 2; ++i) {
        /* A nested resume uses the real clock. Do not give the second
         * claim a timestamp in its future on fast machines. */
        uint64_t now = chain->start + i*5000;
        while (keel_monotonic_now_ns() < now) keel_wait_spin_yield();
        ready_task_t* item = kova_fair_pick(w, now, &stolen);
        CHECK(item && !stolen);
#ifdef KOVA_RT_TEST_HOOKS
        kova_sched_clock_counts = (kova_sched_clock_counts_t){0};
#endif
        kova_fair_dispatch(w, &w->obs, item);
#ifdef KOVA_RT_TEST_HOOKS
        if (!i) {
            CHECK(kova_sched_clock_counts.wall == 2);
            CHECK(kova_sched_clock_counts.cpu == 2);
        }
#endif
        CHECK(!kova_sched_stackless_lease());
    }
}

static void lifo_lease(void) {
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 4);
    CHECK(ws);
    kova_resource_group_t g = {.weight = 1024, .max_parallelism = 1,
        .generation = 1, .cpu_rate_ns = UINT64_MAX, .refs = 1};
    kova_group_shared_t shared;
    CHECK(kova_credit_init(&g, &shared, 0));
    chain_t chain = {0};
    init_task(&chain.first, &g, 0, 0, false);
    init_task(&chain.next, &g, 0, 0, false);
    chain.first.task.arg = chain.next.task.arg = (uintptr_t)&chain;
    ws->ready.poll = chain_poll;
    CHECK(keel_ws_sched_spawn(ws, run_chain, &chain) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(ws, keel_monotonic_now_ns()+5000000000ULL));
    CHECK(chain.polls == 2 && shared.next_lease_id == 4);
    CHECK(!shared.active_running && g.refs == 1);
    keel_ws_sched_destroy(ws);
    kova_credit_destroy(&g);
}

static ready_task_t* turn(ws_worker_t* w, uint64_t now, uint64_t cpu) {
    kova_run_lease_t lease;
    ready_task_t* item = kova_fair_take(w, now, &lease);
    CHECK(item && lease.reserved_cpu_ns);
    kova_fair_finish(w, &lease, now+cpu, cpu);
    return item;
}

enum { GROUPS = 1024 };

typedef struct {
    ws_worker_t* worker;
    kova_resource_group_t* groups;
    atomic_uint* published;
} group_race_t;

static void publish_and_drain(void* arg) {
    group_race_t* race = arg;
    ws_worker_t* w = race->worker;
    ready_task_t* tasks = calloc(GROUPS, sizeof(*tasks));
    CHECK(tasks);
    for (unsigned i = 0; i < GROUPS; ++i) {
        tasks[i].group = race->groups+i;
        tasks[i].owner_only = true;
        CHECK(kova_fair_ingest(w, tasks+i, 1));
    }
    ++*race->published;
    while (*race->published != 3) keel_wait_spin_yield();
    for (unsigned i = 0; i < GROUPS; ++i) {
        ready_task_t* t = turn(w, i+2, 10000);
        CHECK(t == &tasks[t->group->id-100] && !t->phase);
        t->phase = 1;
    }
    CHECK(!kova_fair_load(w));
    free(tasks);
}

static void sparse_groups(void) {
    fixture_t f = {0};
    setup(&f);
    kova_resource_group_t* groups = keel_task_aligned_alloc(GROUPS * sizeof(*groups));
    kova_group_shared_t* credits = keel_task_aligned_alloc(GROUPS * sizeof(*credits));
    ready_task_t* tasks = calloc(GROUPS, sizeof(*tasks));
    CHECK(groups && credits && tasks);
    for (unsigned i = 0; i < GROUPS; ++i) {
        groups[i] = (kova_resource_group_t){
            .id = 100+i, .generation = 1, .parent = f.g, .refs = 1,
            .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
        };
        CHECK(kova_credit_init(groups+i, credits+i, 0));
        tasks[i].group = groups+i;
        CHECK(kova_fair_ingest(f.w+i%3, tasks+i, 1));
    }
#ifdef KOVA_RT_TEST_HOOKS
    size_t locals;
    CHECK(kova_fair_storage(f.w, &locals) == GROUPS+1 && locals == GROUPS);
#endif
    /* Equal shares across all workers, including remote claims. */
    for (unsigned i = 0; i < GROUPS; ++i) {
        ready_task_t* task = turn(f.w+(i+1)%3, i+2, 10000);
        CHECK(task->group->shared->next_lease_id == 1);
        CHECK(kova_fair_ingest(f.w+(task-tasks)%3, task, i+3));
    }
    for (unsigned i = 0; i < GROUPS; ++i)
        CHECK(turn(f.w+i%3, GROUPS+i+3, 10000)->group->shared->next_lease_id == 2);
#ifdef KOVA_RT_TEST_HOOKS
    CHECK(kova_fair_storage(f.w, &locals) <= 65);
    CHECK(locals <= 64);
#endif
    /* Reuse the owner addresses with fresh generations. Race first
     * publication, shared ancestor updates and the last settlement. */
    for (unsigned i = 0; i < GROUPS; ++i) {
        CHECK(groups[i].refs == 1);
        kova_credit_destroy(groups+i);
        ++groups[i].generation;
        CHECK(kova_credit_init(groups+i, credits+i, 0));
    }
    atomic_uint published = 0;
    group_race_t race[3];
    keel_os_thread_t threads[3];
    for (unsigned i = 0; i < 3; ++i) {
        race[i] = (group_race_t){f.w+i, groups, &published};
        CHECK(keel_os_thread_start(threads+i, publish_and_drain, race+i));
    }
    for (unsigned i = 0; i < 3; ++i) keel_os_thread_join(threads[i]);
    for (unsigned i = 0; i < GROUPS; ++i) {
        CHECK(groups[i].refs == 1 && credits[i].next_lease_id == 3);
        kova_credit_destroy(groups+i);
    }
#ifdef KOVA_RT_TEST_HOOKS
    CHECK(kova_fair_storage(f.w, &locals) <= 65 && locals <= 3*64);
#endif
    free(tasks);
    keel_task_aligned_free(credits);
    keel_task_aligned_free(groups);
    teardown(&f);
}

extern kova_resource_group_t* kova_rg_get(uint64_t, uint64_t);
extern void kova_rg_put(uint64_t, uint64_t);

static void registry_generations(void) {
    fixture_t f = {0};
    setup(&f);
    kova_resource_group_config_t config = {.weight = 1024, .max_parallelism = 3,
        .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
    kova_resource_group_handle_t root, child;
    CHECK(!kova_rg_create(&f, 0, 0, &config, &root));
    uint64_t generation = 0;
    for (unsigned i = 0; i < 1024; ++i) {
        CHECK(!kova_rg_create(&f, root.id, root.generation, &config, &child));
        CHECK(child.generation > generation);
        generation = child.generation;
        kova_resource_group_t* g = kova_rg_get(child.id, generation);
        CHECK(g);
        managed_t t = {0};
        init_task(&t, g, 0, i+1, false);
        ws_worker_t* w = f.w+i%3;
        t.task.run.pin = (uintptr_t)w;
        CHECK(kova_fair_ingest(w, sl_item(&t.task), 1));
        kova_run_lease_t lease;
        CHECK(kova_fair_take(w, 2, &lease) == sl_item(&t.task));
        CHECK(lease.group_generation == generation && lease.lease_id == 1);
        kova_rg_put(child.id, generation);
        kova_rg_release(child.id, generation);
        /* The registry owner can disappear before the last lease settles. */
        kova_fair_finish(w, &lease, 1002, 1000);
#ifdef KOVA_RT_TEST_HOOKS
        size_t locals;
        CHECK(kova_fair_storage(w, &locals) == 1 && locals == 0);
#endif
    }
    kova_rg_release(root.id, root.generation);
    teardown(&f);
}

static void native_debt_across_eviction(void) {
    fixture_t f = {0};
    setup(&f);
    enum { DORMANT = 80 };
    kova_resource_group_t* low = keel_task_aligned_alloc(sizeof(*low));
    kova_resource_group_t* sib = keel_task_aligned_alloc(sizeof(*sib));
    kova_resource_group_t* dormant = keel_task_aligned_alloc(DORMANT * sizeof(*dormant));
    kova_group_shared_t* low_c = keel_task_aligned_alloc(sizeof(*low_c));
    kova_group_shared_t* sib_c = keel_task_aligned_alloc(sizeof(*sib_c));
    kova_group_shared_t* dormant_c = keel_task_aligned_alloc(DORMANT * sizeof(*dormant_c));
    ready_task_t* dormant_t = calloc(DORMANT, sizeof(*dormant_t));
    CHECK(low && sib && dormant && low_c && sib_c && dormant_c && dormant_t);

    *low = (kova_resource_group_t){
        .id = 200, .generation = 1, .parent = f.g, .refs = 1,
        .weight = 256, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
    };
    *sib = (kova_resource_group_t){
        .id = 201, .generation = 1, .parent = f.g, .refs = 1,
        .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
    };
    CHECK(kova_credit_init(low, low_c, 0));
    CHECK(kova_credit_init(sib, sib_c, 0));
    for (unsigned i = 0; i < DORMANT; ++i) {
        dormant[i] = (kova_resource_group_t){
            .id = 300+i, .generation = 1, .parent = f.g, .refs = 1,
            .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
        };
        CHECK(kova_credit_init(dormant+i, dormant_c+i, 0));
        dormant_t[i].group = dormant+i;
    }

    ready_task_t low_t = {.group = low};
    ready_task_t sib_t = {.group = sib}, sib_t2 = {.group = sib};
    CHECK(kova_fair_ingest(f.w, &low_t, 1));
    CHECK(kova_fair_ingest(f.w, &sib_t, 1));
    CHECK(kova_fair_ingest(f.w, &sib_t2, 1));
    /* Low-weight group consumes 50,000 ns -> 200,000 vns debt while sib stays runnable at 0. */
    CHECK(turn(f.w, 2, 50000) == &low_t);

    /* Evict low's sparse storage via >64 dormant native groups while sib stays runnable. */
    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(kova_fair_ingest(f.w, dormant_t+i, 100+i));
        ready_task_t* picked = turn(f.w, 100+i, 1000);
        while (picked == &sib_t || picked == &sib_t2) {
            CHECK(kova_fair_ingest(f.w, picked, 101+i));
            picked = turn(f.w, 101+i, 1000);
        }
        CHECK(picked == dormant_t+i);
    }
#ifdef KOVA_RT_TEST_HOOKS
    size_t locals;
    /* Heavy sparse storage is bounded even while low's compact debt persists. */
    CHECK(kova_fair_storage(f.w, &locals) <= 67 && locals <= 65);
#endif

    /* Republish the live low generation. Because sib remains continuously runnable
     * (never sleeping), it must receive the full weighted catch-up debt before
     * low runs again. */
    CHECK(kova_fair_ingest(f.w, &low_t, 1000));
    unsigned sib_catchup = 0;
    for (unsigned i = 0; i < 12; ++i) {
        ready_task_t* t = turn(f.w, 1001+i*10000, 10000);
        CHECK(t == &sib_t || t == &sib_t2);
        ++sib_catchup;
        CHECK(kova_fair_ingest(f.w, t, 11001+i*10000));
    }
    CHECK(sib_catchup == 12);

    /* Now both compete normally: weight 1024 vs 256 -> sib gets ~4x low's turns. */
    unsigned low_turns = 0, sib_turns = 0;
    for (unsigned i = 0; i < 40; ++i) {
        ready_task_t* t = turn(f.w, 200000+i*10000, 10000);
        if (t == &low_t) ++low_turns;
        else { CHECK(t == &sib_t || t == &sib_t2); ++sib_turns; }
        CHECK(kova_fair_ingest(f.w, t, 210000+i*10000));
    }
    CHECK(low_turns >= 6 && low_turns <= 10 && sib_turns >= 30 && sib_turns <= 34);

    /* Push low far ahead with 50,000 ns (200,000 vns), evict low again,
     * then reuse low's address with generation 2: stale gen 1 debt must NOT leak. */
    ready_task_t* t;
    while ((t = turn(f.w, 700002, 50000)) != &low_t) {
        CHECK(t == &sib_t || t == &sib_t2);
        CHECK(kova_fair_ingest(f.w, t, 700003));
    }
    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(kova_fair_ingest(f.w, dormant_t+i, 800000+i));
        ready_task_t* p = turn(f.w, 800000+i, 1000);
        while (p == &sib_t || p == &sib_t2) {
            CHECK(kova_fair_ingest(f.w, p, 800001+i));
            p = turn(f.w, 800001+i, 1000);
        }
        CHECK(p == dormant_t+i);
    }
    CHECK(low->refs == 1);
    kova_credit_destroy(low);
    low->generation = 2;
    CHECK(kova_credit_init(low, low_c, 0));
    CHECK(kova_fair_ingest(f.w, &low_t, 900000));
    unsigned saw_new_gen = 0;
    for (unsigned i = 0; i < 4; ++i) {
        ready_task_t* p = turn(f.w, 900001+i*10000, 10000);
        if (p == &low_t) ++saw_new_gen;
        CHECK(kova_fair_ingest(f.w, p, 910001+i*10000));
    }
    CHECK(saw_new_gen >= 1);

    /* Drain all three tasks cleanly. */
    for (unsigned i = 0; i < 3; ++i) {
        ready_task_t* p = turn(f.w, 999999, 1);
        CHECK(p == &low_t || p == &sib_t || p == &sib_t2);
    }
    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(dormant[i].refs == 1);
        kova_credit_destroy(dormant+i);
    }
    CHECK(low->refs == 1 && sib->refs == 1);
    kova_credit_destroy(low);
    kova_credit_destroy(sib);
    free(dormant_t);
    keel_task_aligned_free(dormant_c);
    keel_task_aligned_free(sib_c);
    keel_task_aligned_free(low_c);
    keel_task_aligned_free(dormant);
    keel_task_aligned_free(sib);
    keel_task_aligned_free(low);
    teardown(&f);
}

static void native_debt_across_parent_eviction(void) {
    fixture_t f = {0};
    setup(&f);
    enum { DORMANT = 80 };
    kova_resource_group_t* parent = keel_task_aligned_alloc(sizeof(*parent));
    kova_resource_group_t* low = keel_task_aligned_alloc(sizeof(*low));
    kova_resource_group_t* sib = keel_task_aligned_alloc(sizeof(*sib));
    kova_resource_group_t* dormant = keel_task_aligned_alloc(DORMANT * sizeof(*dormant));
    kova_group_shared_t* parent_c = keel_task_aligned_alloc(sizeof(*parent_c));
    kova_group_shared_t* low_c = keel_task_aligned_alloc(sizeof(*low_c));
    kova_group_shared_t* sib_c = keel_task_aligned_alloc(sizeof(*sib_c));
    kova_group_shared_t* dormant_c = keel_task_aligned_alloc(DORMANT * sizeof(*dormant_c));
    ready_task_t* dormant_t = calloc(DORMANT, sizeof(*dormant_t));
    CHECK(parent && low && sib && dormant && parent_c && low_c && sib_c && dormant_c && dormant_t);

    *parent = (kova_resource_group_t){
        .id = 400, .generation = 1, .parent = f.g, .refs = 1,
        .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
    };
    *low = (kova_resource_group_t){
        .id = 401, .generation = 1, .parent = parent, .refs = 1,
        .weight = 256, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
    };
    *sib = (kova_resource_group_t){
        .id = 402, .generation = 1, .parent = parent, .refs = 1,
        .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
    };
    CHECK(kova_credit_init(parent, parent_c, 0));
    CHECK(kova_credit_init(low, low_c, 0));
    CHECK(kova_credit_init(sib, sib_c, 0));
    for (unsigned i = 0; i < DORMANT; ++i) {
        dormant[i] = (kova_resource_group_t){
            .id = 500+i, .generation = 1, .parent = f.g, .refs = 1,
            .weight = 1024, .max_parallelism = 3, .cpu_rate_ns = UINT64_MAX
        };
        CHECK(kova_credit_init(dormant+i, dormant_c+i, 0));
        dormant_t[i].group = dormant+i;
    }

    ready_task_t low_t = {.group = low};
    ready_task_t sib_t = {.group = sib}, sib_t2 = {.group = sib};
    CHECK(kova_fair_ingest(f.w, &low_t, 1));
    CHECK(kova_fair_ingest(f.w, &sib_t, 1));
    CHECK(kova_fair_ingest(f.w, &sib_t2, 1));
    /* Low accumulates 200,000 vns debt while sib stays runnable at 0. */
    CHECK(turn(f.w, 2, 50000) == &low_t);
    /* Drain sib so parent becomes idle too while low still owes 200,000 vns. */
    CHECK(turn(f.w, 3, 1) == &sib_t);
    CHECK(turn(f.w, 4, 1) == &sib_t2);

    /* Evict low, sib, AND the idle native parent via >64 dormant sibling groups. */
    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(kova_fair_ingest(f.w, dormant_t+i, 100+i));
        CHECK(turn(f.w, 100+i, 1000) == dormant_t+i);
    }
#ifdef KOVA_RT_TEST_HOOKS
    size_t locals;
    CHECK(kova_fair_storage(f.w, &locals) <= 66 && locals <= 64);
#endif

    /* Republish parent, sib (2 tasks so it stays runnable), and low.
     * Even though parent itself was evicted, low's ~199,999 vns relative debt
     * must be reattached and sib must run all 19 catch-up turns before low! */
    CHECK(kova_fair_ingest(f.w, &sib_t, 1000));
    CHECK(kova_fair_ingest(f.w, &sib_t2, 1000));
    CHECK(kova_fair_ingest(f.w, &low_t, 1000));
    for (unsigned i = 0; i < 19; ++i) {
        ready_task_t* t = turn(f.w, 1001+i*10000, 10000);
        CHECK(t == &sib_t || t == &sib_t2);
        CHECK(kova_fair_ingest(f.w, t, 11001+i*10000));
    }

    /* Drain all three tasks cleanly. */
    for (unsigned i = 0; i < 3; ++i) {
        ready_task_t* p = turn(f.w, 300000, 1);
        CHECK(p == &low_t || p == &sib_t || p == &sib_t2);
    }

    /* Also verify parent generation reuse does NOT leak stale child debt. */
    CHECK(kova_fair_ingest(f.w, &low_t, 400000));
    CHECK(kova_fair_ingest(f.w, &sib_t, 400000));
    CHECK(kova_fair_ingest(f.w, &sib_t2, 400000));
    ready_task_t* first;
    while ((first = turn(f.w, 400001, 50000)) != &low_t) {
        CHECK(first == &sib_t || first == &sib_t2);
        CHECK(kova_fair_ingest(f.w, first, 400002));
    }
    CHECK(turn(f.w, 400003, 1));
    CHECK(turn(f.w, 400004, 1));
    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(kova_fair_ingest(f.w, dormant_t+i, 500000+i));
        CHECK(turn(f.w, 500000+i, 1000) == dormant_t+i);
    }
    CHECK(low->refs == 1 && sib->refs == 1);
    kova_credit_destroy(low);
    kova_credit_destroy(sib);
    CHECK(parent->refs == 1);
    kova_credit_destroy(parent);
    parent->generation = 2;
    low->generation = 2;
    sib->generation = 2;
    CHECK(kova_credit_init(parent, parent_c, 0));
    CHECK(kova_credit_init(low, low_c, 0));
    CHECK(kova_credit_init(sib, sib_c, 0));
    CHECK(kova_fair_ingest(f.w, &sib_t, 600000));
    CHECK(kova_fair_ingest(f.w, &sib_t2, 600000));
    CHECK(kova_fair_ingest(f.w, &low_t, 600000));
    unsigned saw_low = 0;
    for (unsigned i = 0; i < 4; ++i) {
        ready_task_t* p = turn(f.w, 600001+i*10000, 10000);
        if (p == &low_t) ++saw_low;
        CHECK(kova_fair_ingest(f.w, p, 610001+i*10000));
    }
    CHECK(saw_low >= 1);
    for (unsigned i = 0; i < 3; ++i) {
        ready_task_t* p = turn(f.w, 700000, 1);
        CHECK(p == &low_t || p == &sib_t || p == &sib_t2);
    }

    for (unsigned i = 0; i < DORMANT; ++i) {
        CHECK(dormant[i].refs == 1);
        kova_credit_destroy(dormant+i);
    }
    CHECK(low->refs == 1 && sib->refs == 1);
    kova_credit_destroy(low);
    kova_credit_destroy(sib);
    CHECK(parent->refs == 1);
    kova_credit_destroy(parent);
    free(dormant_t);
    keel_task_aligned_free(dormant_c);
    keel_task_aligned_free(sib_c);
    keel_task_aligned_free(low_c);
    keel_task_aligned_free(parent_c);
    keel_task_aligned_free(dormant);
    keel_task_aligned_free(sib);
    keel_task_aligned_free(low);
    keel_task_aligned_free(parent);
    teardown(&f);
}

static void bulk_registered_retirement(void) {
    fixture_t f = {0};
    setup(&f);
    kova_resource_group_config_t config = {.weight = 1024, .max_parallelism = 3,
        .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
    kova_resource_group_handle_t root, keep, *children = calloc(GROUPS, sizeof(*children));
    CHECK(children);
    CHECK(!kova_rg_create(&f, 0, 0, &config, &root));
    CHECK(!kova_rg_create(&f, root.id, root.generation, &config, &keep));
    kova_resource_group_t* keep_g = kova_rg_get(keep.id, keep.generation);
    CHECK(keep_g);

    managed_t keep_task = {0};
    init_task(&keep_task, keep_g, 0, 0, false);
    keep_task.task.run.pin = (uintptr_t)f.w;
    CHECK(kova_fair_ingest(f.w, sl_item(&keep_task.task), 1));
    kova_run_lease_t lease;
    CHECK(kova_fair_take(f.w, 2, &lease) == sl_item(&keep_task.task));
    kova_fair_finish(f.w, &lease, 1002, 1000);

    /* Publish and drain 1024 registered children while their handles are still live. */
    for (unsigned i = 0; i < GROUPS; ++i) {
        CHECK(!kova_rg_create(&f, root.id, root.generation, &config, children+i));
        kova_resource_group_t* g = kova_rg_get(children[i].id, children[i].generation);
        CHECK(g);
        managed_t t = {0};
        init_task(&t, g, 0, i+1, false);
        ws_worker_t* w = f.w + (i % 3);
        t.task.run.pin = (uintptr_t)w;
        CHECK(kova_fair_ingest(w, sl_item(&t.task), 1));
        CHECK(kova_fair_take(w, 2, &lease) == sl_item(&t.task));
        kova_rg_put(children[i].id, children[i].generation);
        kova_fair_finish(w, &lease, 1002, 1000);
    }
#ifdef KOVA_RT_TEST_HOOKS
    size_t locals;
    CHECK(kova_fair_storage(f.w, &locals) == GROUPS + 2 && locals == GROUPS + 1);
#endif
    /* Now release ALL 1024 child handles, leaving them retired on registered. */
    for (unsigned i = 0; i < GROUPS; ++i)
        kova_rg_release(children[i].id, children[i].generation);

    /* Dispatch ONLY the already-indexed keep group (zero lookup misses). */
    for (unsigned i = 0; i < 200; ++i) {
        keep_task.hot.ready_since_ns = 0;
        CHECK(kova_fair_ingest(f.w, sl_item(&keep_task.task), 2000 + i*100));
        CHECK(kova_fair_take(f.w, 2001 + i*100, &lease) == sl_item(&keep_task.task));
        kova_fair_finish(f.w, &lease, 2051 + i*100, 50);
    }
#ifdef KOVA_RT_TEST_HOOKS
    CHECK(kova_fair_storage(f.w, &locals) == 2 && locals == 1);
#endif
    kova_rg_put(keep.id, keep.generation);
    kova_rg_release(keep.id, keep.generation);
    kova_rg_release(root.id, root.generation);
    free(children);
    teardown(&f);
}

static void rejected_native(void) {
    fixture_t f = {0};
    setup(&f);
    CHECK(keel_os_mutex_init(&f.sched.admission.gate));
    f.g->max_parallelism = 1;
    kova_run_lease_t held;
    CHECK(kova_credit_reserve(f.g, KOVA_CPU_ORDINARY, KOVA_CPU_BASE_NS, 1, &held));
    kova_resource_ticket_t ticket;
    ready_task_t task = {.sched = &f.sched, .admission_ticket = &ticket};
    CHECK(kova_credit_admit(&task, f.g));
    ticket.state = KOVA_TICKET_COMMITTED;
    CHECK(kova_fair_ingest(f.w, &task, 1));
    bool stolen = false;
    CHECK(kova_fair_pick(f.w+1, 1, &stolen) == &task && stolen);
    ready_task_t sibling = {.group = f.g+1, .owner_only = true};
    CHECK(kova_fair_ingest(f.w, &sibling, 1));
    uint64_t start = keel_monotonic_now_ns();
    kova_fair_dispatch(f.w+1, NULL, &task);
    CHECK(!f.sched.injection.has_tasks && kova_fair_load(f.w) == 2);
    CHECK(!f.shared->stats[0].cpu_actual_ns && f.shared->next_lease_id == 1);
    uint64_t retry = kova_fair_next_refill(f.w, start);
    CHECK(retry > start && retry != UINT64_MAX);
    CHECK(!kova_fair_pick(f.w+1, retry-1, &stolen));
    kova_credit_settle(&held, retry, 0);
    /* Tie with an unserved sibling. Even one virtual nanosecond of bogus
     * service on rejection would let that sibling take the first turn. */
    CHECK(turn(f.w, retry, 1) == &task);
    CHECK(turn(f.w, retry+1, 1) == &sibling);
    kova_credit_retire(&task, true);
    keel_os_mutex_destroy(&f.sched.admission.gate);
    teardown(&f);
}

static void parent_share(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t parent = {.group = f.g}, child = {.group = f.g+1};
    CHECK(kova_fair_ingest(f.w, &child, 1));
    CHECK(kova_fair_ingest(f.w, &parent, 1));
    unsigned direct = 0;
    for (unsigned i = 0; i < 600; ++i) {
        ready_task_t* t = turn(f.w, 1+i*10000, 10000);
        CHECK(t == &parent || t == &child);
        direct += t == &parent;
        CHECK(direct >= (i+1)/2 && direct <= (i+2)/2);
        CHECK(kova_fair_ingest(f.w, t, 10001+i*10000));
    }
    turn(f.w, 6000001, 1);
    turn(f.w, 6000002, 1);
    teardown(&f);
}

static void bandwidth(void) {
    fixture_t f = {0};
    setup(&f);
    managed_t t[10] = {0};
    for (int i = 0; i < 10; ++i) {
        init_task(t+i, f.g, i%5, i%5 == 3, i%5 == 4);
        CHECK(kova_fair_ingest(f.w, sl_item(&t[i].task), 1));
    }
    unsigned counts[5] = {0};
    for (unsigned i = 0; i < 16000; ++i) {
        uint64_t now = 100 + i * 2500;
        ready_task_t* item = turn(f.w, now, 2500);
        unsigned j = 0;
        while (j < 10 && item != sl_item(&t[j].task)) ++j;
        CHECK(j < 10);
        ++counts[j%5];
        CHECK(counts[3] <= (i+1+20)/2);
        t[j].hot.ready_since_ns = 0;
        CHECK(kova_fair_ingest(f.w, item, now));
    }
    CHECK(counts[4] == 1000);
    CHECK(counts[3] >= 7990 && counts[3] <= 8010);
    CHECK(counts[1] >= 3480 && counts[1] <= 3520);
    CHECK(counts[0] >= 2605 && counts[0] <= 2645);
    CHECK(counts[2] >= 855 && counts[2] <= 895);
    for (unsigned i = 0; i < 10; ++i) turn(f.w, 40000100, 1);
    teardown(&f);
}

static void promotion(void) {
    fixture_t f = {0};
    setup(&f);
    managed_t t[5] = {0};
    for (int i = 0; i < 5; ++i) {
        init_task(t+i, f.g, i == 0 ? 1 : 2, 0, i >= 3);
        CHECK(kova_fair_ingest(f.w, sl_item(&t[i].task), 1));
    }
    CHECK(turn(f.w, 1, 10000) == sl_item(&t[3].task));
    CHECK(turn(f.w, 250001, 10000) == sl_item(&t[4].task));
    CHECK(turn(f.w+1, 500001, 2000) == sl_item(&t[1].task));
    CHECK(t[1].hot.ready_since_ns == 1 && t[1].hot.last_worker == 1 && !t[1].hot.flags);
    CHECK(turn(f.w, 500002, 2000) == sl_item(&t[2].task));
    CHECK(turn(f.w, 500003, 2000) == sl_item(&t[0].task));
    teardown(&f);
}

static void pinned_ancestors(void) {
    fixture_t f = {0};
    setup(&f);
    ready_task_t a = {.group = f.g+3, .owner_only = true};
    ready_task_t b = {.group = f.g+1, .owner_only = true};
    ready_task_t peer = {.group = f.g+2};
    CHECK(kova_fair_ingest(f.w, &a, 1));
    CHECK(kova_fair_ingest(f.w+1, &b, 1));
    CHECK(kova_fair_ingest(f.w+2, &peer, 1));
    kova_run_lease_t held;
    CHECK(kova_fair_take(f.w, 1, &held) == &a);
    /* The reservation raises the ancestor's key on the other pin path. */
    CHECK(turn(f.w+1, 2, 10000) == &peer);
    CHECK(kova_fair_ingest(f.w+2, &peer, 3));
    kova_fair_finish(f.w, &held, 4, 3);
    CHECK(turn(f.w+1, 5, 10000) == &b);
    CHECK(turn(f.w, 6, 10000) == &peer);
    teardown(&f);
}

static void distant_lanes(void) {
    fixture_t f = {0};
    setup(&f);
    f.sched.num_workers = 130;
    ws_worker_t far = {.sched = &f.sched, .index = 129};
    ws_worker_t mid = {.sched = &f.sched, .index = 64};
    managed_t tasks[5] = {0};
    for (unsigned i = 0; i < 5; ++i)
        init_task(tasks+i, f.g, i < 2 ? 2 : 0, i < 3 ? 0 : 9-i, false);
    tasks[2].task.run.pin = (uintptr_t)&far;
    CHECK(kova_fair_ingest(&far, sl_item(&tasks[0].task), 1));
    CHECK(kova_fair_ingest(&mid, sl_item(&tasks[1].task), 2));
    CHECK(kova_fair_ingest(&far, sl_item(&tasks[2].task), 3));
    CHECK(kova_fair_ingest(&mid, sl_item(&tasks[3].task), 4));
    CHECK(kova_fair_ingest(&far, sl_item(&tasks[4].task), 5));
    CHECK(turn(&mid, 6, 1000) == sl_item(&tasks[4].task));
    CHECK(turn(f.w, 7, 1000) == sl_item(&tasks[3].task));
    CHECK(turn(&mid, 500001, 1000) == sl_item(&tasks[0].task));
    CHECK(turn(f.w, 500002, 1000) == sl_item(&tasks[1].task));
    kova_run_lease_t lease;
    CHECK(!kova_fair_take(&mid, 500003, &lease));
    CHECK(turn(&far, 500004, 1000) == sl_item(&tasks[2].task));
    ready_task_t a = {.group = f.g}, b = {.group = f.g};
    CHECK(kova_fair_ingest(&mid, &a, 500005));
    CHECK(kova_fair_ingest(&far, &b, 500005));
    CHECK(turn(&far, 500006, 1000) == &b);
    CHECK(turn(&far, 500007, 1000) == &a);
    teardown(&f);
}

static void deadline_pages(void) {
    fixture_t f = {0};
    setup(&f);
    managed_t* t = calloc(150, sizeof(*t));
    CHECK(t);
    for (int i = 0; i < 150; ++i) {
        init_task(t+i, f.g, 0, 75-i/2, false);
        CHECK(kova_fair_ingest(f.w+(i%2), sl_item(&t[i].task), 1));
    }
    for (int i = 148; i >= 0; i -= 2) {
        CHECK(turn(f.w, 2, 1000) == sl_item(&t[i].task));
        CHECK(turn(f.w, 2, 1000) == sl_item(&t[i+1].task));
    }
    free(t);
    teardown(&f);
}

static void pinned_deadline_credit(void) {
    fixture_t f = {0};
    setup(&f);
    f.sched.num_workers = 1;
    managed_t deadline = {0}, ordinary = {0};
    init_task(&deadline, f.g, 0, 1, false);
    init_task(&ordinary, f.g, 0, 0, false);
    deadline.task.run.pin = (uintptr_t)f.w;
    ready_task_t *d = sl_item(&deadline.task), *o = sl_item(&ordinary.task);
    CHECK(kova_fair_ingest(f.w, d, 1));
    CHECK(turn(f.w, 1, KOVA_CPU_BASE_NS) == d);
    CHECK(kova_fair_ingest(f.w, d, 50001));
    CHECK(kova_fair_ingest(f.w, o, 50001));
    CHECK(turn(f.w, 50001, KOVA_CPU_MIN_NS) == o);
    CHECK(kova_fair_ingest(f.w, o, 52001));
    CHECK(turn(f.w, 52001, KOVA_CPU_MIN_NS) == d);
    CHECK(turn(f.w, 54001, KOVA_CPU_MIN_NS) == o);
    teardown(&f);
}

static void refill_order(void) {
    fixture_t f = {0};
    setup(&f);
    managed_t tasks[4] = {0};
    for (unsigned i = 0; i < 2; ++i) {
        kova_resource_group_t* g = f.g+i+1;
        g->deadline_rate_ns = 1000000 * (i+1);
        init_task(tasks+i, g, 0, 1, false);
        init_task(tasks+i+2, g, 0, 2, false);
        CHECK(kova_fair_ingest(f.w+i, sl_item(&tasks[i].task), 1));
        CHECK(turn(f.w, 1, 50000) == sl_item(&tasks[i].task));
    }
    for (unsigned i = 0; i < 2; ++i)
        CHECK(kova_fair_ingest(f.w+i, sl_item(&tasks[i+2].task), 50001));
    kova_run_lease_t lease;
    CHECK(!kova_fair_take(f.w, 50001, &lease));
    uint64_t first = kova_fair_next_refill(f.w, 50001);
    CHECK(first != UINT64_MAX && turn(f.w, first, 1000) == sl_item(&tasks[3].task));
    uint64_t second = kova_fair_next_refill(f.w, first);
    CHECK(second > first && second != UINT64_MAX);
    CHECK(turn(f.w, second, 1000) == sl_item(&tasks[2].task));
    CHECK(kova_fair_next_refill(f.w, second) == UINT64_MAX);
    teardown(&f);
}

static void deadline_rate(void) {
    fixture_t f = {0};
    setup(&f);
    f.g->deadline_rate_ns = 1000000;
    managed_t t[2] = {0};
    for (int i = 0; i < 2; ++i) {
        init_task(t+i, f.g, 0, 1, false);
        CHECK(kova_fair_ingest(f.w, sl_item(&t[i].task), 1));
    }
    CHECK(turn(f.w, 1, 50000) == sl_item(&t[0].task));
    kova_run_lease_t lease;
    CHECK(!kova_fair_take(f.w, 50001, &lease));
    uint64_t refill = kova_fair_next_refill(f.w, 50001);
    CHECK(refill >= 2000000 && refill <= 2050001);
    CHECK(turn(f.w, refill, 2000) == sl_item(&t[1].task));
    teardown(&f);
}

extern bool kova_rg_bind_current(uint64_t, uint64_t);

typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    kova_resource_group_handle_t group;
    unsigned polls;
} sleeper_t;

static void sleeper_destroy(void* arg) { (void)arg; }

static void sleeper_resume(void* arg) {
    sleeper_t* s = arg;
    keel_sl_task_layout_t* task = keel_sl_current_ctx()->sched_task_view;
    if (!s->polls++) {
        kova_resource_group_config_t config = {.weight = 1024, .max_parallelism = 1,
            .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
        CHECK(!kova_rg_create((void*)task->sched, 0, 0, &config, &s->group));
        CHECK(kova_rg_bind_current(s->group.id, s->group.generation));
        CHECK(keel_sl_sleep_try(1000000) == KEEL_SL_PENDING);
        CHECK(keel_sl_sleep_arm(1000000) == KEEL_IO_OK);
        return;
    }
    ws_worker_t* w = kova_sched_active_worker();
    kova_task_sched_sidecar_t* hot = kova_sched_sidecar(task);
    CHECK(w && atomic_load(kova_fair_cell(w)));
    CHECK(hot && hot->group->id == s->group.id && hot->last_worker == w->index);
    CHECK(!hot->ready_since_ns && !(hot->flags & KOVA_QUEUE_OWNER_MASK));
    CHECK(keel_sl_sleep_try(1000000) == KEEL_IO_OK);
    s->resume = NULL;
}

static void* sleeper_entry(void* arg) { return arg; }

extern keel_sl_sched_t* kova_sl_attach(keel_ws_sched_t*, size_t);
extern bool kova_sched_set_priority(uint64_t, uint8_t);

static void deadline_then_finish(void* arg) {
    sleeper_t* s = arg;
    CHECK(kova_sched_set_priority(keel_monotonic_now_ns() + 1000000, 0));
    s->resume = NULL; /* Complete without an enqueue to consume the reservation. */
}

static void check_edf_available(void* arg) {
    ws_worker_t* w = kova_sched_active_worker();
    keel_sl_task_layout_t probe = {0};
    CHECK(w && kova_sched_edf_admit(w, &probe));
    CHECK(kova_sched_edf_cancel(w->sched, &probe));
    atomic_store((atomic_bool*)arg, true);
}

static void deadline_retirement(void) {
    keel_sched_options_t options = {.flags = 1};
    keel_ws_sched_t* pool = kova_ws_create_with_options(1, 1, &options);
    CHECK(pool && pool->ready.edf);
    keel_sl_sched_t* sl = kova_sl_attach(pool, 1);
    CHECK(sl);
    for (unsigned i = 0; i < 16; ++i) {
        sleeper_t s = {.resume = deadline_then_finish, .destroy = sleeper_destroy};
        CHECK(keel_sl_sched_spawn(sl, sleeper_entry, &s) == KEEL_SPAWN_OK);
        CHECK(keel_sl_sched_wait_idle(sl, keel_monotonic_now_ns() + 5000000000ULL));
        /* The sole worker can run this probe only after recycling the task. */
        atomic_bool checked = false;
        CHECK(keel_ws_sched_spawn(pool, check_edf_available, &checked) == KEEL_SPAWN_OK);
        CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
        CHECK(atomic_load(&checked) && !s.resume);
    }
    keel_sl_sched_destroy(sl);
    keel_ws_sched_destroy(pool);
}

static void bound_timer_wake(void) {
    keel_sl_sched_t* sl = keel_sl_sched_create(1, 8);
    sleeper_t s = {.resume = sleeper_resume, .destroy = sleeper_destroy};
    CHECK(sl);
    CHECK(keel_sl_sched_spawn(sl, sleeper_entry, &s) == KEEL_SPAWN_OK);
    CHECK(keel_sl_sched_wait_idle(sl, keel_monotonic_now_ns()+5000000000ULL));
    CHECK(s.polls == 2);
    keel_sl_sched_destroy(sl);
    CHECK(!kova_rg_close(s.group.id, s.group.generation));
    kova_rg_release(s.group.id, s.group.generation);
}

typedef struct {
    keel_coro_frame_hdr_t frame;
    keel_sl_sched_t* sched;
    kova_resource_group_handle_t group;
    sleeper_t peer;
    unsigned turns;
    bool precise, due;
    atomic_bool prepared, injected;
    atomic_uint ran;
} backlog_t;

static void unbound_timer(void* arg) {
    sleeper_t* peer = arg;
    if (!peer->polls++) {
        CHECK(keel_sl_sleep_try(1000000) == KEEL_SL_PENDING);
        CHECK(keel_sl_sleep_arm(1000000) == KEEL_IO_OK);
        return;
    }
    CHECK(keel_sl_sleep_try(1000000) == KEEL_IO_OK);
    peer->resume = NULL;
}

static void peer_first_poll(void* arg) {
    sleeper_t* peer = arg;
    ws_worker_t* w = kova_sched_active_worker();
    CHECK(w->pops == 17 && atomic_load(&w->sched->injection.has_tasks));
    ++peer->polls;
    peer->resume = NULL;
}

static int32_t poll_backlog(keel_coro_frame_hdr_t* frame, keel_task_ctx_t* ctx) {
    backlog_t* b = (void*)frame;
    if (!b->turns++) {
        /* Submit before binding so the peer must get its first deque turn. */
        CHECK(!keel_sl_sched_spawn(b->sched, sleeper_entry, &b->peer));
        keel_sl_task_layout_t* task = ctx->sched_task_view;
        kova_resource_group_config_t cfg = {.weight = 1024, .max_parallelism = 1,
            .cpu_rate_ns = UINT64_MAX, .deadline_rate_ns = UINT64_MAX};
        CHECK(!kova_rg_create((void*)task->sched, 0, 0, &cfg, &b->group));
        CHECK(kova_rg_bind_current(b->group.id, b->group.generation));
        if (!b->precise) {
            ws_worker_t* w = kova_sched_active_worker();
            atomic_store(&b->prepared, true);
            while (!atomic_load(&b->injected)) keel_wait_spin_yield();
            w->pops = 15;
            w->deque_due = false;
            w->injection_age = 7;
        }
    }
    if (!b->peer.resume) return KEEL_POLL_READY;
    if (b->precise && b->peer.polls && !b->due) {
        /* Make the timer due while the sole worker still owns this poll.
         * The driver fires it outside dispatch into run_next. */
        b->due = true;
        uint64_t due = keel_monotonic_now_ns() + 1000000;
        while (keel_monotonic_now_ns() < due) keel_wait_spin_yield();
    }
    CHECK(b->turns <= 64);
    return keel_sl_park_commit(ctx, KEEL_SL_PARK_YIELD, 0, NULL, NULL);
}

static keel_coro_frame_hdr_t* init_backlog(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    backlog_t* b = arg;
    keel_coro_frame_link(ctx, &b->frame, poll_backlog, NULL, "rt053.backlog", sizeof(*b), 0);
    return &b->frame;
}

static void injected_turn(void* arg) {
    backlog_t* b = arg;
    atomic_fetch_add(&b->ran, 1);
}

static void first_poll_under_backlog(bool precise) {
    keel_ws_sched_t* pool = keel_ws_sched_create(1, 128);
    CHECK(pool);
    backlog_t b = {.precise = precise, .sched = kova_sl_attach(pool, 8),
                   .peer = {.resume = precise ? unbound_timer : peer_first_poll, .destroy = sleeper_destroy}};
    CHECK(b.sched && !keel_sl_sched_spawn_frame(b.sched, init_backlog, &b, NULL));
    if (!precise) {
        while (!atomic_load(&b.prepared)) keel_wait_spin_yield();
        for (unsigned i = 0; i < 128; ++i)
            CHECK(!keel_ws_sched_spawn(pool, injected_turn, &b));
        atomic_store(&b.injected, true);
    }
    CHECK(keel_sl_sched_wait_idle(b.sched, keel_monotonic_now_ns() + 5000000000ULL));
    keel_sl_sched_destroy(b.sched);
    CHECK(keel_ws_sched_wait_idle(pool, keel_monotonic_now_ns() + 5000000000ULL));
    CHECK(b.ran == (precise ? 0 : 128));
    keel_ws_sched_destroy(pool);
    CHECK(b.peer.polls == (precise ? 2 : 1));
    CHECK(!kova_rg_close(b.group.id, b.group.generation));
    kova_rg_release(b.group.id, b.group.generation);
}

int main(void) {
#ifdef KOVA_RT_TEST_HOOKS
    idle_clocks();
#endif
    first_poll_under_backlog(false);
    if (kova_pal_timer_capability() == KOVA_NANOSECOND_WAIT) first_poll_under_backlog(true);
    lifo_lease();
    bound_timer_wake();
    deadline_retirement();
    CHECK(kova_lifo_budget(2, 1, 20000) == 1);
    CHECK(!kova_lifo_budget(3, 1, 2));
    CHECK(!kova_lifo_budget(0, 1, 20001));
    bandwidth();
    pinned_deadline_credit();
    refill_order();
    deadline_rate();
    pinned_ancestors();
    distant_lanes();
    deadline_pages();
    promotion();
    sparse_groups();
    native_debt_across_eviction();
    native_debt_across_parent_eviction();
    registry_generations();
    bulk_registered_retirement();
    simultaneous();
    rejected_native();
    parent_share();
    hierarchy();
    admission_cap();
    growth();
}
