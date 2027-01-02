#pragma once
#include "rt_sched_internal.h"

#define KOVA_PRECISE_HORIZON_NS UINT64_C(2000000)
#define KOVA_PRECISE_DEFAULT_CAPACITY 4096u

uint64_t kova_precise_delay(uint64_t now, uint64_t next, bool more_due);

#include "kova/runtime/rt_io.h"

enum { KOVA_NO_TIMER, KOVA_MILLISECOND_WAIT, KOVA_NANOSECOND_WAIT };
int kova_pal_timer_capability(void);

typedef struct {
    uint32_t slot;
    uint64_t generation;
} kova_precise_ticket_t;

/* Init/destroy bracket all submissions, cancellations and owner turns.
 * Zero capacity selects the default. The owner must retire all tickets
 * before destroy. A successful arm borrows entry through on_reclaim. */
bool kova_precise_init(ws_worker_t* owner, uint32_t capacity);
void kova_precise_shutdown(ws_worker_t* owner);
bool kova_precise_destroy(ws_worker_t* owner);
keel_io_err_t kova_precise_arm(ws_worker_t* owner, kova_tw_entry_t* entry,
                               uint64_t deadline, uint64_t now, bool remote,
                               kova_precise_ticket_t* ticket);
bool kova_precise_cancel(ws_worker_t* owner, kova_precise_ticket_t ticket);
bool kova_precise_service(ws_worker_t* owner, uint64_t now);
#ifdef KOVA_RT_TEST_HOOKS
uint32_t kova_precise_next_unused(ws_worker_t* w);

void kova_precise_set_clock(ws_worker_t* owner, uint64_t (*clock)(void));
#endif
