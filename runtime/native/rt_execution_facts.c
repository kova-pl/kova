#include "rt_execution_facts.h"
#include "task_envelope.h"

_Static_assert(sizeof(keel_task_envelope_64b_t) == 64, "Envelope ABI");
_Static_assert(sizeof(KovaExecutionFactsViewV1) == 64, "bounded facts ABI");
#include "rt_stackless_internal.h"

/* bytes is an offset marker, not part of the allocation prefix. */
_Static_assert(offsetof(keel_sl_task_layout_t, bytes) == 256, "StacklessTask ABI");

void kova_meter_init(KovaExecutionMeter* m, uint64_t id, uint64_t quantum, uint64_t limit) {
    *m = (KovaExecutionMeter){
        .view = {.task_id = id, .fuel = quantum}, .quantum = quantum, .epoch_limit = limit
    };
}

static void charge(KovaExecutionMeter* m, uint32_t bit, uint64_t* total, uint64_t end) {
    if (end == UINT64_MAX || end < m->start || end - m->start > UINT64_MAX - *total)
        m->view.unknown_flags |= bit;
    else
        *total += end - m->start;
}

static bool waiting(KovaExecutionPhase phase) {
    return phase == KOVA_READY || phase == KOVA_PARKED;
}

void kova_meter_transition(KovaExecutionMeter* m, KovaExecutionPhase next,
                           uint64_t wall, uint64_t cpu) {
    KovaExecutionFactsViewV1* v = &m->view;
    if (m->phase == KOVA_READY) charge(m, KOVA_FACT_READY, &v->ready_ns, wall);
    else if (m->phase == KOVA_PARKED) charge(m, KOVA_FACT_PARKED, &v->parked_ns, wall);
    else if (m->phase != KOVA_FINISHED) {
        charge(m, KOVA_FACT_CPU, &v->cpu_ns, cpu);
        if (m->phase == KOVA_CLEANUP || m->phase == KOVA_DROP)
            charge(m, KOVA_FACT_CLEANUP, &v->cleanup_ns, cpu);
        if (m->phase == KOVA_DROP) charge(m, KOVA_FACT_DROP, &v->cascade_drop_ns, cpu);
    }
    if (next == KOVA_RUNNING && waiting(m->phase)) v->fuel = m->quantum;
    if (next != KOVA_READY) v->capabilities = 0;
    m->phase = next;
    m->start = waiting(next) ? wall : cpu;
}

/* A request is valid only at the current cooperative point. No forced
 * suspension, no inference of Yield from Poll, no interrupt during Drop. */
bool kova_meter_checkpoint(KovaExecutionMeter* m, uint64_t cost, uint64_t epoch,
                           uint32_t caps) {
    if (m->phase != KOVA_RUNNING) return false;
    m->view.capabilities = caps & (KOVA_CAP_POLL | KOVA_CAP_YIELD |
                                   KOVA_CAP_MIGRATE | KOVA_CAP_CANCEL);
    m->view.fuel = cost < m->view.fuel ? m->view.fuel - cost : 0;
    return (caps & KOVA_CAP_YIELD) &&
           ((m->quantum && !m->view.fuel) || (m->epoch_limit && epoch >= m->epoch_limit));
}
