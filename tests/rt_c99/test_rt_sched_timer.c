#include "keel/runtime/rt_internal.h"

#include <stdlib.h>

enum { TIMER_COUNT = 16384 };

static void check(bool valid) {
    if (!valid) abort();
}

int main(void) {
    keel_deadline_queue_t queue = {0};
    keel_deadline_queue_t other = {0};
    keel_timer_node_t* nodes = calloc(TIMER_COUNT, sizeof(*nodes));
    check(nodes != NULL);

    /* Reverse-deadline insertion, with four FIFO peers per deadline. */
    for (size_t i = 0; i < TIMER_COUNT; i++) {
        kova_timer_insert(&queue, &nodes[i], UINT64_MAX - (i / 4));
    }
    for (size_t i = 0; i < TIMER_COUNT; i += 4) {
        check(!kova_timer_remove(&other, &nodes[i]));
        check(kova_timer_remove(&queue, &nodes[i]));
        check(!kova_timer_remove(&queue, &nodes[i]));
    }
    for (size_t group = TIMER_COUNT / 4; group > 0; group--) {
        uint64_t deadline = UINT64_MAX - (group - 1);
        check(kova_timer_next(&queue) == deadline);
        check(kova_timer_pop(&queue, deadline - 1) == NULL);
        for (size_t peer = 1; peer < 4; peer++) {
            keel_timer_node_t* node = &nodes[4 * (group - 1) + peer];
            check(kova_timer_pop(&queue, deadline) == node);
            check(node->queue == NULL);
        }
    }
    check(kova_timer_next(&queue) == 0);
    check(kova_timer_pop(&queue, UINT64_MAX) == NULL);

    /* Already elapsed deadlines can be armed after the anchor has advanced. */
    kova_timer_insert(&queue, &nodes[0], 10);
    kova_timer_insert(&queue, &nodes[1], 2);
    kova_timer_insert(&queue, &nodes[2], 9);
    kova_timer_insert(&queue, &nodes[3], 2);
    check(kova_timer_next(&queue) == 2);
    check(kova_timer_pop(&queue, 2) == &nodes[1]);
    check(kova_timer_pop(&queue, 2) == &nodes[3]);
    check(kova_timer_next(&queue) == 9);
    check(kova_timer_remove(&queue, &nodes[2]));
    check(kova_timer_pop(&queue, 10) == &nodes[0]);
    check(kova_timer_next(&queue) == 0);
    free(nodes);
    return 0;
}
