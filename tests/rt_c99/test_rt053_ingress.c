#include "rt_sched_mail.h"
#include <stdlib.h>

#define CHECK(x) do { if (!(x)) abort(); } while (0)

int main(void) {
    ws_worker_t worker = {0};
    unsigned last[3] = {0};
    for (unsigned turn = 1; turn <= 100000; ++turn) {
        unsigned i = kova_ingress_select(&worker, 7, true, true, !(turn % 128), turn);
        if (i < 3) {
            CHECK(turn - last[i] <= 10);
            last[i] = turn;
            kova_ingress_served(&worker, i, turn);
        }
        for (unsigned j = 0; j < 3; ++j) CHECK(turn - last[j] < 10);
    }
    for (unsigned turn = 0; turn < 300; ++turn) {
        unsigned i = kova_ingress_select(&worker, 7, false, true, true, 110000 + turn);
        CHECK(i == 1 || i == 2);
        kova_ingress_served(&worker, i, 110000 + turn);
    }
    CHECK(worker.injection_age == 255);
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 110301) == 0);
    worker = (ws_worker_t){0};
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 19999) == 3);
    CHECK(kova_ingress_select(&worker, 7, true, true, false, 20000) == 0);
    kova_ingress_served(&worker, 0, 20000);
    CHECK(kova_ingress_select(&worker, 7, true, true, true, 20001) == 1);
    CHECK(kova_ingress_select(&worker, 5, true, false, true, 20001) == 2);
}
