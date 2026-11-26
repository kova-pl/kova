#include "../b4_cpu_compute/cpu.h"
#include "../b2_gc_tail_latency/heap.h"

int main(void) {
    if (run_cpu() != 0) return 1;
    return run_heap();
}
