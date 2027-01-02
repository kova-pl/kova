#include "rt_sched_idle.h"
#include "rt_sched_precise.h"
#undef NDEBUG
#include <assert.h>
#include <stdio.h>

static unsigned fires, reclaims;
static uint64_t last;
static kova_tw_entry_t* previous;
static void fire(kova_tw_entry_t* e, void* arg) {
    assert(e->deadline_ns >= last);
    if (e->deadline_ns == last) assert(e > previous);
    previous = e;
    last = e->deadline_ns;
    ++fires;
}
static void reclaim(kova_tw_entry_t* e, void* arg) { ++reclaims; }

static uint64_t now;
static uint64_t virtual_clock(void) { return now; }
static atomic_bool go;
static ws_worker_t owner;
static kova_precise_ticket_t ticket;
static void remote_cancel(void* unused) {
    while (!atomic_load(&go)) keel_wait_spin_yield();
    assert(kova_precise_cancel(&owner, ticket));
}

static void park_owner(void* arg) {
    ws_worker_t* w = arg;
    uint32_t epoch = kova_sched_idle_prepare(w);
    kova_sched_idle_wait(w, epoch, keel_monotonic_now_ns() + 5000000000ULL);
    kova_sched_idle_cancel(w);
}

static void targeted_wake(void) {
    ws_worker_t workers[2] = {0};
    ready_sched_t sched = {.workers = workers, .num_workers = 2};
    for (unsigned i = 0; i < 2; ++i) {
        workers[i].sched = &sched;
        workers[i].index = i;
        assert(kova_sched_idle_init(workers + i));
    }
    assert(kova_precise_init(workers, 1));
    assert(kova_sched_idle_try_search(workers + 1));
    kova_tw_entry_t entry = {0};
    kova_precise_ticket_t t;
    for (unsigned i = 0; i < 2; ++i) {
        keel_os_thread_t thread;
        assert(keel_os_thread_start(&thread, park_owner, workers));
        uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
        while ((atomic_load(&workers->idle->word) & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED) {
            assert(keel_monotonic_now_ns() < limit);
            keel_wait_spin_yield();
        }
        if (!i) assert(!kova_precise_arm(workers, &entry, 100, 0, true, &t));
        else assert(kova_precise_cancel(workers, t));
        assert((atomic_load(&workers->idle->word) & KOVA_IDLE_MASK) != KOVA_IDLE_PARKED);
        keel_os_thread_join(thread);
        assert(!kova_precise_service(workers, 1));
        assert(atomic_load(&workers->precise.next_ns) == (i ? UINT64_MAX : 100));
    }
    kova_sched_idle_stop_searching(workers + 1);
    assert(kova_precise_destroy(workers));
    kova_sched_idle_destroy(workers);
    kova_sched_idle_destroy(workers + 1);
}

static void count_event(kova_tw_entry_t* e, void* arg) {
    ++*(unsigned*)arg;
}

static void remote_churn(void) {
    enum { TURNS = 8, BURST = 40 };
    ws_worker_t w = {0};
    kova_tw_entry_t noise[TURNS * BURST] = {0}, due[TURNS] = {0};
    kova_precise_ticket_t t;
    unsigned fired = 0, reclaimed = 0;
    assert(kova_precise_init(&w, TURNS * (BURST + 1)));
    for (unsigned turn = 0; turn < TURNS; ++turn) {
        due[turn].on_fire = count_event;
        due[turn].arg = &fired;
        assert(!kova_precise_arm(&w, due + turn, 10, 0, false, &t));
        // Replenish faster than even a full service slice can drain.
        for (unsigned i = 0; i < BURST; ++i) {
            kova_tw_entry_t* e = &noise[turn * BURST + i];
            e->on_reclaim = count_event;
            e->arg = &reclaimed;
            assert(!kova_precise_arm(&w, e, 100, 0, true, &t));
            assert(kova_precise_cancel(&w, t));
        }
        assert(kova_precise_service(&w, 20));
        if (fired <= turn) assert(kova_precise_service(&w, 20));
        assert(fired == turn + 1);
    }
    assert(reclaimed && reclaimed < TURNS * BURST);
    while (kova_precise_service(&w, 20)) {}
    assert(reclaimed == TURNS * BURST);
    assert(kova_precise_destroy(&w));
}

static void promotion(void) {
    kova_timer_wheel_t wheel;
    kova_tw_entry_t entry = {.on_fire = fire, .on_reclaim = reclaim};
    assert(kova_timer_wheel_init(&wheel, 0));
    owner.timer_wheel = &wheel;
    assert(kova_precise_init(&owner, 1));
#ifdef KOVA_RT_TEST_HOOKS
    kova_precise_set_clock(&owner, virtual_clock);
#else
    now = keel_monotonic_now_ns();
#endif
    uint64_t d = now + 5750000;
    uint64_t key = (d - 2000000) / 1000000 * 1000000;
    assert(!kova_precise_arm(&owner, &entry, d, now, false, &ticket));
    assert(kova_timer_wheel_next_deadline(&wheel) == key);
    assert(kova_precise_arm(&owner, &entry, d, now, false, &ticket) == KEEL_IO_LIMIT_EXCEEDED);
    now = key;
    kova_timer_wheel_tick(&wheel, now);
    assert(owner.precise.promoted == 1 && atomic_load(&owner.precise.next_ns) == d);
    assert(!kova_precise_service(&owner, d - 1));
    assert(fires == 77 && reclaims == 97);
    assert(!kova_precise_service(&owner, d));
    assert(fires == 78 && reclaims == 98);

    now = d;
    d += 500000000;
    assert(!kova_precise_arm(&owner, &entry, d, now, false, &ticket));
    assert(wheel.overflow_count == 1 && kova_precise_cancel(&owner, ticket));
    while (kova_precise_service(&owner, now)) {}
    assert(!wheel.overflow_count && reclaims == 99);
    assert(!kova_precise_arm(&owner, &entry, d, now, false, &ticket));
    now = d + 1;
    kova_timer_wheel_tick(&wheel, now);
#ifdef KOVA_RT_TEST_HOOKS
    assert(owner.precise.late_promotions == 1);
#else
    while (kova_precise_service(&owner, now)) {}
#endif
    assert(fires == 79 && reclaims == 100);
    for (unsigned i = 0; i < 32; ++i) {
        atomic_store(&go, false);
        assert(!kova_precise_arm(&owner, &entry, now + 6000000, now, false, &ticket));
        keel_os_thread_t thread;
        assert(keel_os_thread_start(&thread, remote_cancel, NULL));
        now += 4000000;
        atomic_store(&go, true);
        kova_timer_wheel_tick(&wheel, now);
        keel_os_thread_join(thread);
        while (kova_precise_service(&owner, now)) {}
        assert(!wheel.count && fires == 79 && reclaims == 101+i);
    }
    assert(kova_precise_destroy(&owner));
    kova_timer_wheel_destroy(&wheel);
}

int main(void) {
    assert(kova_precise_delay(8, 7, false) == 0);
    assert(kova_precise_delay(8, UINT64_MAX, false) == UINT64_MAX);
    assert(kova_precise_delay(8, 15, true) == 0);
    ws_worker_t w = {0};
    kova_tw_entry_t entries[97] = {0};
    kova_precise_ticket_t tickets[97];
    assert(kova_precise_init(&w, 96));
    if (kova_pal_timer_capability() != KOVA_NANOSECOND_WAIT) {
        assert(kova_precise_arm(&w, entries, 10, 0, false, tickets) == KEEL_IO_OTHER);
        assert(kova_precise_destroy(&w));
        puts("precision unsupported");
        return 0;
    }
    for (unsigned i = 0; i < 96; ++i) {
        entries[i].on_fire = fire;
        entries[i].on_reclaim = reclaim;
        assert(kova_precise_arm(&w, entries+i, 10 + i*13%17, 0, false, tickets+i) == KEEL_IO_OK);
    }
    assert(!kova_precise_destroy(&w));
    assert(kova_precise_arm(&w, entries+96, 10, 0, false, tickets+96) == KEEL_IO_LIMIT_EXCEEDED);
    assert(atomic_load(&w.precise.next_ns) == 10);
    assert(!kova_precise_service(&w, 9));
    assert(!fires && !reclaims);
    for (unsigned i = 0; i < 96; i += 5) {
        assert(kova_precise_cancel(&w, tickets[i]));
        assert(!kova_precise_cancel(&w, tickets[i]));
    }
    assert(kova_precise_service(&w, 30));
    assert(reclaims <= 32);
    while (kova_precise_service(&w, 30)) {}
    assert(fires == 76 && reclaims == 96);
    assert(atomic_load(&w.precise.next_ns) == UINT64_MAX);
    assert(kova_precise_arm(&w, entries, 40, 30, true, tickets+96) == KEEL_IO_OK);
    assert(atomic_load(&w.precise.next_ns) <= 30);
    for (unsigned i = 0; i < 96; ++i) assert(!kova_precise_cancel(&w, tickets[i]));
    assert(!kova_precise_service(&w, 39));
    assert(atomic_load(&w.precise.next_ns) == 40);
    while (kova_precise_service(&w, 40)) {}
    assert(fires == 77 && reclaims == 97);
    assert(kova_precise_destroy(&w));
    entries[0] = (kova_tw_entry_t){0};
    assert(kova_precise_init(&w, 0));
#ifdef KOVA_RT_TEST_HOOKS
    assert(kova_precise_next_unused(&w) == 0);
#endif
    assert(!kova_precise_arm(&w, entries, 10, 0, false, tickets));
    assert(tickets[0].slot == 0 && kova_precise_cancel(&w, tickets[0]));
    while (kova_precise_service(&w, 0)) {}
    assert(!kova_precise_arm(&w, entries, 20, 0, true, tickets + 1));
    assert(tickets[1].slot == 0 && !kova_precise_cancel(&w, tickets[0]));
#ifdef KOVA_RT_TEST_HOOKS
    assert(kova_precise_next_unused(&w) == 1);
#endif
    kova_precise_shutdown(&w);
    assert(kova_precise_destroy(&w));
    remote_churn();
    targeted_wake();
    promotion();
    puts("precise order, quota, cancellation, reuse and remote admission passed");
}
