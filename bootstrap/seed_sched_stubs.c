#include "../runtime/native/rt_sched_deque.h"
#include "../runtime/native/rt_sched_park.h"
#include "../runtime/native/rt_sched_tpc.h"
#include "../runtime/native/rt_stackless_internal.h"
#include "../runtime/native/rt_causal_internal.h"
#include "../runtime/native/rt_task_local_internal.h"
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_keel_abi.h"
#include <stdlib.h>

/* The bootstrap compiler can fall back to the scheduler injection queue
 * before it has compiled the Kova runtime archive. */
bool kova_sched_deque_push(kova_sched_deque_t* deque, uintptr_t task) {
    (void)deque;
    (void)task;
    return false;
}

uintptr_t kova_sched_deque_pop(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

uintptr_t kova_sched_deque_steal(kova_sched_deque_t* deque) {
    (void)deque;
    return 0;
}

/* The seed uses the injection queue only. It has no stackless tasks,
 * priority lanes or deadline heap until it builds the Kova core. */
uint32_t kova_sched_deque_depth(uintptr_t deque) {
    (void)deque;
    return 0;
}

uintptr_t kova_mail_consume(_Atomic uintptr_t* head, uintptr_t* tail, _Atomic uintptr_t* stub) {
    if (*tail != (uintptr_t)stub || atomic_load(head) != (uintptr_t)stub) abort();
    return 0;
}

void kova_sched_edf_repair(uintptr_t heap, size_t count, size_t index) {
    (void)heap; (void)count; (void)index;
    abort();
}

uint32_t kova_sched_local_victim(uintptr_t nodes, uint32_t count, uint32_t thief, uint32_t fallback) {
    (void)nodes; (void)count; (void)thief;
    return fallback;
}

uint32_t kova_sched_priority_lane(bool normal, bool high, bool background, bool deadline,
                                  bool outside, uint32_t urgent, uint32_t elevated,
                                  uint32_t age, uint32_t local) {
    (void)outside; (void)urgent; (void)elevated; (void)age; (void)local;
    if (normal || high || background || deadline) abort();
    return 4; /* regular worker */
}

void kova_sched_worker_register(_Atomic uint32_t* word, uint32_t epoch) {
    atomic_store(word, epoch);
}

bool kova_sched_worker_wait(_Atomic uint32_t* word, uint32_t epoch, uint64_t deadline_ns) {
    if (atomic_load(word) != epoch) return false;
    kova_sched_os_wait(word, epoch, deadline_ns);
    return true;
}

uint32_t kova_sched_park_begin(kova_sched_park_t* park) {
    uint32_t epoch = atomic_load(&park->epoch);
    atomic_fetch_add(&park->sleepers, 1);
    return epoch;
}

void kova_sched_park_end(kova_sched_park_t* park) {
    atomic_fetch_sub(&park->sleepers, 1);
}

void kova_sched_park_wait(kova_sched_park_t* park, uint32_t epoch, uint64_t deadline_ns) {
    kova_sched_os_wait(&park->epoch, epoch, deadline_ns);
}

void kova_sched_park_publish(kova_sched_park_t* park, size_t count) {
    atomic_fetch_add(&park->epoch, 1);
    uint32_t sleepers = atomic_load(&park->sleepers);
    if (sleepers) kova_sched_os_wake(&park->epoch, count < sleepers ? (uint32_t)count : sleepers);
}

/* The stage-1 link precedes compilation of the full timer wheel. */
void kova_timer_insert(keel_deadline_queue_t* queue, keel_timer_node_t* node, uint64_t deadline) {
    keel_timer_node_t* prev = NULL;
    keel_timer_node_t** link = &queue->buckets[0].head;
    while (*link && (*link)->deadline <= deadline) {
        prev = *link;
        link = &prev->next;
    }
    *node = (keel_timer_node_t){queue, prev, *link, deadline};
    if (*link) (*link)->prev = node;
    *link = node;
}

bool kova_timer_remove(keel_deadline_queue_t* queue, keel_timer_node_t* node) {
    if (node->queue != queue) return false;
    if (node->prev) node->prev->next = node->next;
    else queue->buckets[0].head = node->next;
    if (node->next) node->next->prev = node->prev;
    node->queue = NULL;
    node->prev = node->next = NULL;
    return true;
}

uint64_t kova_timer_next(keel_deadline_queue_t* queue) {
    keel_timer_node_t* head = queue->buckets[0].head;
    return head ? head->deadline : 0;
}

keel_timer_node_t* kova_timer_pop(keel_deadline_queue_t* queue, uint64_t now) {
    keel_timer_node_t* head = queue->buckets[0].head;
    if (!head || head->deadline > now) return NULL;
    kova_timer_remove(queue, head);
    return head;
}

/* Stage-1 uses these three scalar operations while emitting kova_rt_core. */
static memory_order seed_order(keel_mem_order_t order) {
    switch (order) {
        case KEEL_MEM_RELAXED: return memory_order_relaxed;
        case KEEL_MEM_ACQUIRE: return memory_order_acquire;
        case KEEL_MEM_RELEASE: return memory_order_release;
        case KEEL_MEM_ACQ_REL: return memory_order_acq_rel;
        default: return memory_order_seq_cst;
    }
}

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* cell, keel_mem_order_t order) {
    return atomic_load_explicit((const _Atomic int64_t*)&cell->value, seed_order(order));
}

void keel_atomic_i64_store(keel_atomic_i64_t* cell, int64_t value, keel_mem_order_t order) {
    atomic_store_explicit((_Atomic int64_t*)&cell->value, value, seed_order(order));
}

int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* cell, int64_t delta, keel_mem_order_t order) {
    return atomic_fetch_add_explicit((_Atomic int64_t*)&cell->value, delta, seed_order(order));
}

/* The portable compiler uses stackful tasks. Resolve stackless references
 * from the native archives until Stage-1 produces the Kova scheduler. */
bool kova_sl_runs_here(keel_sl_sched_t* sched) { (void)sched; return false; }

void kova_sl_park_link_task(void* task) { (void)task; abort(); }
void kova_sl_park_unlink_task(void* task) { (void)task; abort(); }

int32_t kova_sl_wait_wake_gen(void* task, int32_t status, uint32_t expected_gen) {
    (void)task; (void)status; (void)expected_gen;
    abort();
}

void kova_sl_timer_wheel_wake(void* sched, void* task, uint32_t expected_gen) {
    (void)sched; (void)task; (void)expected_gen;
    abort();
}

int32_t kova_chan1_wait_blocking_slow(void* ch, int64_t value, int64_t* out_slot,
                                      bool send, bool reserve, void* cancel, int64_t deadline) {
    (void)ch; (void)value; (void)out_slot; (void)send; (void)reserve; (void)cancel; (void)deadline;
    abort();
}

bool kova_slock_push_cleanup(void* lock, int32_t kind) {
    (void)lock; (void)kind;
    abort();
}

int32_t kova_select_arm_stackless(const void* arms, size_t count, void* cancel, int64_t deadline,
                                  size_t* winner_out, void* op, void* ctx,
                                  void** state_out, uint64_t* deadline_out) {
    (void)arms; (void)count; (void)cancel; (void)deadline; (void)winner_out;
    (void)op; (void)ctx; (void)state_out; (void)deadline_out;
    abort();
}

int32_t kova_select_finish_stackless(void* state, void* op, size_t* winner_out,
                                     bool timed_out, bool canceled) {
    (void)state; (void)op; (void)winner_out; (void)timed_out; (void)canceled;
    abort();
}

int32_t keel_once_begin_stackless(void* once, void* cancel, int64_t deadline,
                                  void* op, void* ctx, void* state,
                                  uint64_t* out_deadline) {
    (void)once; (void)cancel; (void)deadline; (void)op; (void)ctx;
    (void)state; (void)out_deadline;
    abort();
}

int32_t keel_singleflight_begin_stackless(
    void* flight, int64_t key, bool cache, void* cancel, int64_t deadline,
    void* op, void* ctx, void* state, void** token_out, int64_t* value_out,
    bool* shared_out, uint64_t* out_deadline) {
    (void)flight; (void)key; (void)cache; (void)cancel; (void)deadline;
    (void)op; (void)ctx; (void)state; (void)token_out; (void)value_out;
    (void)shared_out; (void)out_deadline;
    abort();
}

void keel_http_wire_scan_fail(int64_t handle, int32_t error) {
    (void)handle; (void)error;
    abort();
}

int32_t kova_vsupervisor_drain_arm_stackless(
    int64_t supervisor, void* op, void* ctx, void* state) {
    (void)supervisor; (void)op; (void)ctx; (void)state;
    abort();
}

void kova_vscope_child_context(void* group, uintptr_t* out_cancel,
                               uint64_t* out_deadline, bool* out_detached) {
    (void)group; (void)out_cancel; (void)out_deadline; (void)out_detached;
    abort();
}

void* kova_vscope_child_subscribe(uintptr_t cancel, void (*notify)(void*), void* arg) {
    (void)cancel; (void)notify; (void)arg;
    abort();
}

void kova_vscope_child_unsubscribe(void* sub) {
    (void)sub;
    abort();
}

void kova_vscope_finish_stackless_child(void* group, int32_t result) {
    (void)group; (void)result;
    abort();
}

void kova_vscope_release_stackless_child(void* group) {
    (void)group;
    abort();
}

int32_t kova_vthread_poll_idle(int64_t manager) {
    (void)manager;
    abort();
}

int64_t kova_vthread_poll_cleanup(int64_t manager, int64_t deadline_ns, int32_t first_poll) {
    (void)manager; (void)deadline_ns; (void)first_poll;
    abort();
}

int32_t kova_tcp_step_connect_begin(int64_t port, int64_t* out_fd) {
    (void)port; (void)out_fd;
    abort();
}
int64_t kova_tcp_step_connect_finish(int64_t fd) {
    (void)fd;
    abort();
}
int64_t kova_tcp_step_accept(int64_t fd) {
    (void)fd;
    abort();
}
int64_t kova_tcp_step_send(int64_t fd, const void* data, int32_t length) {
    (void)fd; (void)data; (void)length;
    abort();
}
int64_t kova_tcp_step_recv(int64_t fd, void* data, int32_t length, bool peek) {
    (void)fd; (void)data; (void)length; (void)peek;
    abort();
}
int32_t kova_tcp_step_recv_str_read(int64_t fd, int64_t max_bytes,
                                    const char** out_str) {
    (void)fd; (void)max_bytes; (void)out_str;
    abort();
}
int64_t kova_udp_step_recv(int64_t fd, void* data, int32_t length) {
    (void)fd; (void)data; (void)length;
    abort();
}

void* kova_offload_default_pool(void) {
    abort();
}
int32_t kova_offload_arm_async(
    void* pool, void* callback, void* arg, void* cancel, bool wait_admission,
    void (*notify_cb)(void*, int32_t), void* notify_ctx, void** out_job) {
    (void)pool; (void)callback; (void)arg; (void)cancel;
    (void)wait_admission; (void)notify_cb; (void)notify_ctx; (void)out_job;
    abort();
}
bool kova_offload_poll_async(void* job, int32_t* out_status, int64_t* out_result) {
    (void)job; (void)out_status; (void)out_result;
    abort();
}
bool kova_offload_cancel_async(void* job) {
    (void)job;
    abort();
}
void kova_offload_release_async(void* job) {
    (void)job;
    abort();
}
bool kova_offload_release_async_detached(void* job) {
    (void)job;
    abort();
}

int64_t kova_http_step_send_parts(
    int64_t handle, const void* head, int64_t head_size, const void* body,
    int64_t body_size, int64_t* sent_inout, uint64_t pending_deadline, int64_t* out_fd,
    uint32_t* out_events, uint64_t* out_deadline) {
    (void)handle; (void)head; (void)head_size; (void)body; (void)body_size;
    (void)sent_inout; (void)pending_deadline; (void)out_fd; (void)out_events; (void)out_deadline;
    abort();
}
int32_t kova_http_step_wait_readable(int64_t handle, int64_t* out_fd,
                                     uint64_t* out_deadline) {
    (void)handle; (void)out_fd; (void)out_deadline;
    abort();
}
int32_t kova_http_step_wait_readable_finish(int64_t handle, int32_t ready) {
    (void)handle; (void)ready;
    abort();
}
int64_t kova_http_step_scan_begin(
    int64_t handle, int32_t track_progress, int64_t limit, int64_t* out_fd,
    uint32_t* out_events, uint64_t* out_deadline) {
    (void)handle; (void)track_progress; (void)limit; (void)out_fd;
    (void)out_events; (void)out_deadline;
    abort();
}
int64_t kova_http_step_scan_next(
    int64_t handle, int32_t header, int64_t limit, int64_t* out_fd,
    uint32_t* out_events, uint64_t* out_deadline) {
    (void)handle; (void)header; (void)limit; (void)out_fd;
    (void)out_events; (void)out_deadline;
    abort();
}
int64_t kova_http_step_shutdown_accept_try(
    void* stop, int64_t listener, int32_t ready, void** out_cancel) {
    (void)stop; (void)listener; (void)ready; (void)out_cancel;
    abort();
}
int32_t kova_http_shutdown_wait_parts(void* stop, void** out_completion,
                                      int64_t* out_deadline) {
    (void)stop; (void)out_completion; (void)out_deadline;
    abort();
}
void* kova_http_step_wire_cancel(int64_t handle) {
    (void)handle;
    abort();
}
bool kova_http_step_wire_stopping(int64_t handle) {
    (void)handle;
    abort();
}

void keel_fn_keel_vthread_entry(int64_t entry, int64_t arg) {
    (void)entry; (void)arg;
    abort();
}

void kova_legacy_drain_run(void* drain) {
    (void)drain;
    abort();
}
void kova_legacy_drain_ready(void* task, keel_exec_rec_t* exec) {
    (void)task; (void)exec;
    abort();
}
void kova_legacy_drain_deadline_add(void* drain, keel_wake_target_t* target,
                                    uint64_t deadline) {
    (void)drain; (void)target; (void)deadline;
    abort();
}
void kova_legacy_drain_deadline_remove(void* drain, keel_wake_target_t* target) {
    (void)drain; (void)target;
    abort();
}
void kova_legacy_task_mgr_stats(const keel_task_mgr_t* manager,
                                keel_task_stats_t* stats) {
    (void)manager; (void)stats;
    abort();
}

void* kova_core_test_alloc(void* ctx, keel_layout_t layout,
                           keel_alloc_err_t* error) {
    (void)ctx; (void)layout; (void)error;
    abort();
}
bool kova_core_test_resize(void* ctx, void* ptr, size_t old_size,
                           size_t align, size_t new_size) {
    (void)ctx; (void)ptr; (void)old_size; (void)align; (void)new_size;
    abort();
}
void* kova_core_test_realloc(void* ctx, void* ptr, size_t old_size,
                             size_t align, size_t new_size,
                             keel_alloc_err_t* error) {
    (void)ctx; (void)ptr; (void)old_size; (void)align; (void)new_size;
    (void)error;
    abort();
}
void kova_core_test_free(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx; (void)ptr; (void)size; (void)align;
    abort();
}

keel_sl_sched_t* keel_sl_sched_create(size_t workers, size_t limit) {
    (void)workers; (void)limit;
    abort();
}
keel_sl_sched_t* keel_sl_sched_create_local(size_t limit) { (void)limit; abort(); }
void keel_sl_sched_destroy(keel_sl_sched_t* sched) { (void)sched; abort(); }
int32_t keel_sl_sched_spawn(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry, void* arg) {
    (void)sched; (void)entry; (void)arg;
    abort();
}
int32_t keel_sl_sched_wait_idle(keel_sl_sched_t* sched, int64_t deadline) {
    (void)sched; (void)deadline;
    abort();
}
void keel_sl_record_stackful_fallback(void) { abort(); }

void kova_sl_wait_wake(void* task, int32_t status) { (void)task; (void)status; abort(); }
void kova_sl_note_suspend(void) { abort(); }
int32_t kova_sl_arm_comutex(void* mutex, void* cancel, int64_t deadline,
                            void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)mutex; (void)cancel; (void)deadline; (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_semaphore(void* sem, void* cancel, int64_t deadline,
                              void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)sem; (void)cancel; (void)deadline; (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_rwlock(void* rw, size_t mode, void* cancel, int64_t deadline,
                           void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)rw; (void)mode; (void)cancel; (void)deadline; (void)op; (void)ctx; (void)state;
    (void)out_deadline;
    abort();
}
size_t kova_sl_wait_state_size(void) { return 0; }
int32_t kova_sl_arm_completion(void* owner, void* cancel, int64_t deadline,
                               void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)owner; (void)cancel; (void)deadline; (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_resource_predicate(uintptr_t owner, uintptr_t callback, uintptr_t first,
                                       uintptr_t second, uintptr_t third,
                                       void* cancel, int64_t deadline, bool fast, bool lock_wait,
                                       void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)owner; (void)callback; (void)first; (void)second; (void)third;
    (void)cancel; (void)deadline; (void)fast; (void)lock_wait;
    (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_oneshot(void* ch, int64_t* out_slot, void* cancel, int64_t deadline,
                            void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)ch; (void)out_slot; (void)cancel; (void)deadline; (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_watch(const void* ch, uint64_t* cursor, int64_t* out_slot,
                          void* cancel, int64_t deadline, void* op, void* ctx,
                          void* state, uint64_t* out_deadline) {
    (void)ch; (void)cursor; (void)out_slot; (void)cancel; (void)deadline;
    (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_broadcast(const void* ch, uint64_t* cursor, int64_t* out_slot,
                              uint64_t* skipped, void* cancel, int64_t deadline,
                              void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)ch; (void)cursor; (void)out_slot; (void)skipped; (void)cancel; (void)deadline;
    (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_arm_mpmc_chan(void* ch, int64_t value, int64_t* out_slot,
                              bool send, bool reserve, void* cancel, int64_t deadline,
                              void* op, void* ctx, void* state, uint64_t* out_deadline) {
    (void)ch; (void)value; (void)out_slot; (void)send; (void)reserve; (void)cancel;
    (void)deadline; (void)op; (void)ctx; (void)state; (void)out_deadline;
    abort();
}
int32_t kova_sl_mutex_try_step(void* lock) { (void)lock; abort(); }
int32_t kova_sl_rwlock_try_read_step(void* lock) { (void)lock; abort(); }
int32_t kova_sl_rwlock_try_write_step(void* lock) { (void)lock; abort(); }
int32_t kova_sl_wait_finish_stackless(void* state, void* op, bool timed_out, bool canceled) {
    (void)state; (void)op; (void)timed_out; (void)canceled;
    abort();
}
int32_t kova_sl_wait_abort_stackless(void* state, void* op) {
    (void)state; (void)op;
    abort();
}
void kova_sl_rwlock_republish_exclusive(void* rw) { (void)rw; abort(); }
int32_t keel_singleflight_finish_stackless(void* call_addr, int32_t status,
                                           void** token_out, int64_t* value_out,
                                           bool* shared_out) {
    (void)call_addr; (void)status; (void)token_out; (void)value_out; (void)shared_out;
    abort();
}
void keel_singleflight_commit(void* token, void* flight, int64_t value, bool success) {
    (void)token; (void)flight; (void)value; (void)success;
    abort();
}
int32_t kova_vscope_join_arm_stackless(int64_t scope, void* op, void* ctx, void* state,
                                       uint64_t* out_deadline, int32_t* out_phase,
                                       int32_t* out_result) {
    (void)scope; (void)op; (void)ctx; (void)state;
    (void)out_deadline; (void)out_phase; (void)out_result;
    abort();
}
int32_t kova_vscope_join_complete_stackless(int64_t scope, int32_t status, int32_t phase,
                                            void* op, void* ctx, void* state,
                                            uint64_t* out_deadline, int32_t* out_phase,
                                            int32_t* out_result) {
    (void)scope; (void)status; (void)phase; (void)op; (void)ctx; (void)state;
    (void)out_deadline; (void)out_phase; (void)out_result;
    abort();
}
int32_t kova_http_shutdown_wait_finish(void* stop, int32_t status) {
    (void)stop; (void)status;
    abort();
}
void kova_sl_read_stats(keel_sl_sched_t* sched, keel_sl_stats_t* stats, bool global) {
    (void)global;
    if (sched) abort();
    *stats = (keel_sl_stats_t){0};
}

/* The seed's virtual-thread handle holds a single stackful scheduler. */
int64_t keel_vthread_isolated_create(int64_t workers, int64_t limit) {
    if (workers < 0 || limit < 0) return 0;
    return (int64_t)(intptr_t)keel_ws_sched_create((size_t)workers, (size_t)limit);
}

void keel_vthread_destroy(int64_t handle) {
    keel_ws_sched_destroy((keel_ws_sched_t*)(intptr_t)handle);
}

int64_t keel_vthread_scope_create(int64_t handle, int64_t deadline) {
    if (!handle || deadline < 0) return 0;
    return (int64_t)(intptr_t)keel_vscope_create_ws((keel_ws_sched_t*)(intptr_t)handle, NULL, deadline);
}

int64_t keel_vthread_scope_join(int64_t handle) {
    return handle ? keel_vscope_join((keel_vscope_t*)(intptr_t)handle) : -1;
}

void keel_vthread_scope_destroy(int64_t handle) { keel_vscope_destroy((keel_vscope_t*)(intptr_t)handle); }


/* The seed never drives thread-per-core shards or their local reactors. */
int64_t keel_vthread_local_create(int64_t max_tasks) { (void)max_tasks; abort(); }
void keel_vthread_scope_cancel(int64_t scope) { (void)scope; abort(); }
bool keel_vthread_scope_poll(int64_t scope) { (void)scope; abort(); }

keel_reactor_t* kova_reactor_local_create(void) { abort(); }

bool kova_reactor_local_turn(keel_reactor_t* reactor, uint64_t limit_ns) {
    (void)reactor; (void)limit_ns;
    abort();
}

bool kova_reactor_local_signal(keel_reactor_t* reactor) { (void)reactor; abort(); }
int64_t kova_tpc_pump(int64_t manager) { (void)manager; abort(); }
