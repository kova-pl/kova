#include "rt_sched_tpc.h"

int main(void) {
    if (kova_tpc_current_id() != -1 || kova_tpc_start(0, 1, false) ||
        kova_tpc_start(1, 0, false)) return 1;
    kova_tpc_group_t* g = kova_tpc_start(2, 4, false);
    if (!g || kova_tpc_affinity(g, 2) != -1) return 2;
    for (unsigned i = 0; i < 2; ++i) {
        if (kova_sched_shard_drive(kova_tpc_endpoint(g, i), 0) != -1) return 7;
        if ((kova_tpc_cpu(g, i) >= 0) != (kova_tpc_affinity(g, i) == KOVA_TPC_PINNED)) return 3;
    }
    kova_tpc_shutdown(g);
    kova_tpc_shutdown(g);
    if (!kova_tpc_join(g)) return 4;
    kova_tpc_destroy(g);
    g = kova_tpc_start(1, 1, true);
#ifdef __APPLE__
    if (g) return 5;
#else
    if (g && kova_tpc_affinity(g, 0) != KOVA_TPC_PINNED) return 6;
#endif
    kova_tpc_destroy(g);
    return 0;
}
