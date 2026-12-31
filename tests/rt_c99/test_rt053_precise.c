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
    puts("precise order, quota, cancellation, reuse and remote admission passed");
}
