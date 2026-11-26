#[path = "../b4_cpu_compute/cpu.rs"]
mod cpu;
#[path = "../b2_gc_tail_latency/heap.rs"]
mod heap;
#[path = "../order/order.rs"]
mod order;

fn main() {
    cpu::run_cpu();
    heap::run_heap();
}
