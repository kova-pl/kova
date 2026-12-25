// Link against the native keel_rt and kova_rt_core archives.
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "../../native/task_envelope.h"
#include "kova/runtime/rt_types.h"

#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>

static void stackful_child(void* arg) {
    const keel_task_envelope_64b_t* parent = arg;
    const keel_task_envelope_64b_t* own = keel_obs_task_envelope_current();
    assert(own != parent && own->span_id == 20);
    assert(keel_obs_task_trace_set(4, 5, 30));
    assert(own->span_id == 30 && parent->span_id == 20);
}

static void* stackless_parent(void* arg) {
    const keel_task_envelope_64b_t* outer = arg;
    const keel_task_envelope_64b_t* own = keel_obs_task_envelope_current();
    assert(own != outer && own->span_id == 10);
    assert(keel_obs_task_trace_set(2, 3, 20));

    int64_t manager = keel_vthread_local_create(0);
    assert(manager);
    assert(keel_vthread_spawn_native(manager, stackful_child, (void*)own) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, 0) == 1);
    assert(keel_obs_task_envelope_current() == own && own->span_id == 20);
    keel_vthread_destroy(manager);
    return NULL;
}

static void test_nested_trace(void) {
    assert(keel_obs_task_trace_set(1, 2, 10));
    const keel_task_envelope_64b_t* outer = keel_obs_task_envelope_current();
    int64_t manager = keel_vthread_local_create(0);
    assert(manager);
    assert(keel_vthread_spawn_stackless(manager, stackless_parent, (void*)outer) == KEEL_SPAWN_OK);
    assert(keel_vthread_join(manager, 0) == 1);
    assert(keel_obs_task_envelope_current() == outer && outer->span_id == 10);
    keel_vthread_destroy(manager);
}

typedef struct {
    _Atomic bool start;
    _Atomic unsigned spent;
    uint64_t budget_address;
} retry_fanout_t;

static void debit_child(void* arg) {
    retry_fanout_t* fanout = arg;
    while (!atomic_load_explicit(&fanout->start, memory_order_acquire)) {}
    assert(keel_obs_task_envelope_current()->retry_budget_ptr.address == fanout->budget_address);
    while (keel_task_debit_retry_budget())
        atomic_fetch_add_explicit(&fanout->spent, 1, memory_order_relaxed);
}

static void* debit_stackless(void* arg) {
    debit_child(arg);
    return NULL;
}

static void test_retry_fanout(void) {
    int64_t manager = keel_vthread_isolated_create(2, 0);
    assert(manager);
    assert(keel_task_bind_retry_budget(37));
    retry_fanout_t fanout = {
        .budget_address = keel_obs_task_envelope_current()->retry_budget_ptr.address,
    };
    atomic_init(&fanout.start, false);
    atomic_init(&fanout.spent, 0);
    assert(fanout.budget_address);
    for (unsigned i = 0; i < 8; ++i) {
        assert(keel_vthread_spawn_native(manager, debit_child, &fanout) == KEEL_SPAWN_OK);
        assert(keel_vthread_spawn_stackless(manager, debit_stackless, &fanout) == KEEL_SPAWN_OK);
    }
    // Every child holds the old counter even after the root replaces it.
    assert(keel_task_bind_retry_budget(2));
    atomic_store_explicit(&fanout.start, true, memory_order_release);
    assert(keel_vthread_join(manager, 0) == 1);
    unsigned spent = atomic_load(&fanout.spent);
    assert(spent == 37);
    assert(keel_task_debit_retry_budget());
    assert(keel_task_debit_retry_budget());
    assert(!keel_task_debit_retry_budget());
    keel_task_clear_retry_budget();
    assert(!keel_obs_task_envelope_current()->retry_budget_ptr.address);
    assert(!keel_task_debit_retry_budget());
    keel_vthread_destroy(manager);
}


extern int64_t keel_buf_new(void);
extern int64_t keel_task_local_push_owned_buffer(int64_t id, int64_t value_address, int64_t buffer);
extern void keel_task_local_pop(int64_t binding);

static void test_task_local_push_owned_buffer_failure_frees_buffer(void) {
    /* 1. Null value_address must free the owned buffer and return 0. */
    int64_t buf_null = keel_buf_new();
    assert(buf_null != 0);
    assert(keel_task_local_push_owned_buffer(99, 0, buf_null) == 0);

    /* 2. Invalid TASK_LOCAL_TRACE (id=1) value must free the owned buffer and return 0. */
    keel_str_t bad_trace = {0};
    keel_str_value_copy(&bad_trace, (const uint8_t*)"not-a-32-hex-trace-id", 21, 0);
    int64_t buf_trace = keel_buf_new();
    assert(buf_trace != 0);
    assert(keel_task_local_push_owned_buffer(1, (int64_t)(intptr_t)&bad_trace, buf_trace) == 0);

    /* 3. Invalid TASK_LOCAL_SPAN (id=5) value (all zeros) must free the owned buffer and return 0. */
    keel_str_t bad_span = {0};
    keel_str_value_copy(&bad_span, (const uint8_t*)"0000000000000000", 16, 0);
    int64_t buf_span = keel_buf_new();
    assert(buf_span != 0);
    assert(keel_task_local_push_owned_buffer(5, (int64_t)(intptr_t)&bad_span, buf_span) == 0);

    /* 4. Valid user slot transfers ownership and keel_task_local_pop frees exactly once. */
    keel_str_t ok_val = {0};
    keel_str_value_copy(&ok_val, (const uint8_t*)"ok", 2, 0);
    int64_t buf_ok = keel_buf_new();
    assert(buf_ok != 0);
    int64_t binding = keel_task_local_push_owned_buffer(99, (int64_t)(intptr_t)&ok_val, buf_ok);
    assert(binding != 0);
    keel_task_local_pop(binding);
}

int main(void) {
    test_nested_trace();
    test_retry_fanout();
    test_task_local_push_owned_buffer_failure_frees_buffer();
    return 0;
}
