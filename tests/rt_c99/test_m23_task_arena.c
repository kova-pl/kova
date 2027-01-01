#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_stackless.h"
#include "kova/runtime/rt_sync.h"
#include "kova/runtime/rt_test.h"
#include "kova/runtime/rt_types.h"
#include "../../runtime/native/rt_stackless_internal.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if !defined(_WIN32)
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
#include <dirent.h>
#endif

extern size_t kova_sl_wait_state_size(void);
extern void* keel_arena_create(int64_t capacity);
extern void keel_arena_destroy(void* mgr);
extern int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host);
extern void keel_http_wire_destroy(int64_t handle);
extern const char* keel_http_wire_scan_take(int64_t handle, int64_t size);
extern keel_async_frame_hdr_t** keel_async_frame_slot(void);
extern int32_t kova_offload_arm_async(void* pool, void* callback, void* arg, void* cancel,
                                      bool wait_admission, void (*notify_cb)(void*, int32_t),
                                      void* notify_ctx, void** out_job);
extern bool kova_offload_poll_async(void* job, int32_t* out_status, int64_t* out_result);
extern void kova_offload_release_async(void* job);
extern int64_t kova_tcp_step_accept(int64_t fd);
extern int64_t kova_tcp_step_recv(int64_t fd, void* data, int32_t length, bool peek);

static int load_atomic_int(const _Atomic int* value) {
    return atomic_load_explicit(value, memory_order_seq_cst);
}

static uint32_t load_atomic_u32(const _Atomic uint32_t* value) {
    return atomic_load_explicit(value, memory_order_seq_cst);
}

static void require(bool cond, const char* fmt, ...) {
    if (cond) return;
    va_list args;
    va_start(args, fmt);
    fputs("m23_task_arena test failure: ", stderr);
    vfprintf(stderr, fmt, args);
    fputc('\n', stderr);
    va_end(args);
    abort();
}

/* ============================================================
 * 1. Frozen ABI Layout & TaskFrameArena Growth / LIFO / Heap-Fallback
 * ============================================================ */

static void test_abi_layout_and_arena(void) {
#if defined(__LP64__) || defined(_WIN64) || defined(__aarch64__) || defined(__x86_64__)
    require(sizeof(keel_coro_frame_hdr_t) == 48, "KeelCoroFrameHeader must be 48B");
    require(offsetof(keel_coro_frame_hdr_t, resume_fn) == 0, "resume_fn @ +0");
    require(offsetof(keel_coro_frame_hdr_t, destroy_fn) == 8, "destroy_fn @ +8");
    require(offsetof(keel_coro_frame_hdr_t, async_hdr) == 16, "async_hdr @ +16");
    require(offsetof(keel_coro_frame_hdr_t, state) == 40, "state @ +40");
    require(offsetof(keel_coro_frame_hdr_t, flags) == 44, "flags @ +44");
    require(sizeof(keel_async_slab_chunk_t) == 32, "slab chunk header must be 32B");
#endif
    require(kova_sl_wait_state_size() <= 512, "SlWaitState size (%zu) must fit 512B buffer",
            kova_sl_wait_state_size());

    keel_task_ctx_t* ctx = keel_task_ctx_create(64u * 1024u);
    require(ctx != NULL, "task ctx create failed");

    uint32_t f1 = 0, f2 = 0, f3 = 0, fheap = KEEL_CORO_HDR_HEAP_FALLBACK;
    void* p1 = keel_task_frame_alloc(ctx, 100, &f1);
    void* p2 = keel_task_frame_alloc(ctx, 300, &f2);
    require(p1 && p2, "arena bump alloc failed");
    require(((uintptr_t)p1 & 15u) == 0 && ((uintptr_t)p2 & 15u) == 0, "16B alignment required");
    require((f1 & KEEL_CORO_HDR_HEAP_FALLBACK) == 0 && (f2 & KEEL_CORO_HDR_HEAP_FALLBACK) == 0,
            "bump alloc must clear HEAP_FALLBACK");
    require((uintptr_t)p2 == (uintptr_t)p1 + 112u, "O(1) bump offset mismatch");

    /* Overflow into 1 KiB chunk */
    void* p3 = keel_task_frame_alloc(ctx, 300, &f3);
    require(p3 != NULL, "overflow chunk alloc failed");
    require((uintptr_t)p3 != (uintptr_t)p2 + 304u, "overflow must use new chunk");

    /* Non-LIFO heap fallback allocation */
    void* ph = keel_task_frame_alloc(ctx, 256, &fheap);
    require(ph != NULL && (fheap & KEEL_CORO_HDR_HEAP_FALLBACK) != 0, "explicit heap fallback failed");
    /* NULL-ctx fallback */
    uint32_t fnull = 0;
    void* pn = keel_task_frame_alloc(NULL, 64, &fnull);
    require(pn != NULL && (fnull & KEEL_CORO_HDR_HEAP_FALLBACK) != 0, "NULL ctx must set HEAP_FALLBACK");

    /* Free non-LIFO heap frames in arbitrary order without disturbing bump slab */
    keel_task_frame_free(ctx, ph, 256, fheap);
    keel_task_frame_free(NULL, pn, 64, fnull);

    /* Free LIFO bump frames */
    keel_task_frame_free(ctx, p3, 300, f3);
    keel_task_frame_free(ctx, p2, 300, f2);
    keel_task_frame_free(ctx, p1, 100, f1);

    keel_task_ctx_free(ctx);
}

/* ============================================================
 * 2. LLDB Async Frame Pointer Chain & Cooperative Cancel Order
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int id;
    int* cancel_log;
    int* cancel_pos;
} lldb_test_frame_t;

static int32_t lldb_dummy_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    (void)h; (void)ctx;
    return KEEL_POLL_PENDING;
}

static int32_t lldb_dummy_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    lldb_test_frame_t* f = (lldb_test_frame_t*)h;
    f->cancel_log[(*f->cancel_pos)++] = f->id;
    keel_task_frame_free(ctx, f, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static void test_lldb_fp_chain_and_cancel(void) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);

    int cancel_log[3] = {-1, -1, -1};
    int cancel_pos = 0;
    const char* names[3] = {"root_fn", "mid_fn", "leaf_fn"};
    uint32_t sites[3] = {0, 3, 7};
    lldb_test_frame_t* frames[3];

    for (int i = 0; i < 3; ++i) {
        uint32_t flags = 0;
        frames[i] = keel_task_frame_alloc(ctx, sizeof(lldb_test_frame_t), &flags);
        require(frames[i] != NULL, "frame alloc %d failed", i);
        frames[i]->id = i;
        frames[i]->cancel_log = cancel_log;
        frames[i]->cancel_pos = &cancel_pos;
        keel_coro_frame_link(ctx, &frames[i]->hdr, lldb_dummy_resume, lldb_dummy_destroy,
                             names[i], sizeof(lldb_test_frame_t), flags);
        frames[i]->hdr.async_hdr.suspend_point = sites[i];
    }

    /* Verify container_of recovery from keel_async_frame_slot() */
    keel_async_frame_hdr_t* cursor = *keel_async_frame_slot();
    for (int i = 2; i >= 0; --i) {
        require(cursor != NULL, "unexpected NULL frame in LLDB chain at %d", i);
        keel_coro_frame_hdr_t* recovered =
            (keel_coro_frame_hdr_t*)((char*)cursor - offsetof(keel_coro_frame_hdr_t, async_hdr));
        require(recovered == &frames[i]->hdr, "container_of recovery mismatch at %d", i);
        cursor = cursor->parent;
    }
    require(cursor == NULL, "root frame parent must be NULL");

    char bt[256] = {0};
    size_t len = keel_async_backtrace_format(bt, sizeof(bt));
    require(len > 0 && strcmp(bt, "leaf_fn@suspend#7 -> mid_fn@suspend#3 -> root_fn") == 0,
            "unexpected async backtrace: '%s'", bt);

    /* Cooperative cancel must unwind leaf -> mid -> root (LIFO) */
    require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY, "cancel must complete");
    require(cancel_pos == 3 && cancel_log[0] == 2 && cancel_log[1] == 1 && cancel_log[2] == 0,
            "cancel order mismatch: %d, %d, %d", cancel_log[0], cancel_log[1], cancel_log[2]);

    keel_sl_swap_ctx(prev);
    keel_task_ctx_free(ctx);
}

/* ============================================================
 * 3. O(1) Iterative Trampoline — 10,000-Deep Recursion in 1 OS Frame
 * ============================================================ */

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t depth;
    int64_t child_out;
    int64_t* out;
    uintptr_t* min_sp;
    uintptr_t* max_sp;
} deep_frame_t;

static keel_coro_frame_hdr_t* deep_init(keel_task_ctx_t* ctx, int64_t depth, int64_t* out,
                                        uintptr_t* min_sp, uintptr_t* max_sp);

static int32_t deep_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    volatile uint8_t stack_probe = 0;
    uintptr_t sp = (uintptr_t)&stack_probe;
    deep_frame_t* f = (deep_frame_t*)h;
    if (sp < *f->min_sp) *f->min_sp = sp;
    if (sp > *f->max_sp) *f->max_sp = sp;

    if (h->state == 0) {
        if (f->depth == 0) {
            *f->out = 0;
            h->resume_fn = NULL;
            h->state = 0xFFFFFFFFu;
            h->flags |= KEEL_CORO_HDR_COMPLETED;
            return KEEL_POLL_READY;
        }
        h->state = 1;
        h->async_hdr.suspend_point = (uint32_t)f->depth;
        keel_coro_frame_hdr_t* child = deep_init(ctx, f->depth - 1, &f->child_out, f->min_sp, f->max_sp);
        if (child) return KEEL_POLL_TAILCALL;
    }
    *f->out = f->child_out + 1;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t deep_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* deep_init(keel_task_ctx_t* ctx, int64_t depth, int64_t* out,
                                        uintptr_t* min_sp, uintptr_t* max_sp) {
    uint32_t flags = 0;
    deep_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "deep frame alloc failed at depth %" PRId64, depth);
    f->depth = depth;
    f->child_out = 0;
    f->out = out;
    f->min_sp = min_sp;
    f->max_sp = max_sp;
    keel_coro_frame_link(ctx, &f->hdr, deep_resume, deep_destroy, "deep_rec", sizeof(*f), flags);
    return &f->hdr;
}

static void test_o1_trampoline_10000_deep(void) {
    /* 10,000 * ~96B = ~960 KiB -> pass 4 MiB arena budget */
    keel_task_ctx_t* ctx = keel_task_ctx_create(4u * 1024u * 1024u);
    require(ctx != NULL, "ctx create failed");
    uintptr_t min_sp = UINTPTR_MAX;
    uintptr_t max_sp = 0;
    int64_t result = -1;
    keel_coro_frame_hdr_t* root = deep_init(ctx, 10000, &result, &min_sp, &max_sp);
    keel_sl_block_on_frame(ctx, root);
    require(result == 10000, "expected 10000, got %" PRId64, result);
    require(max_sp - min_sp < 4096u, "trampoline must use O(1) OS stack (delta=%zu)",
            (size_t)(max_sp - min_sp));
    keel_task_ctx_free(ctx);
}

/* ============================================================
 * 4. TaskLocalCtx Migration Across 4 OS Worker Threads
 * ============================================================ */

typedef struct {
    int task_id;
    int64_t local_key;
    _Atomic int* completed;
    _Atomic int* errors;
} migrate_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    migrate_arg_t arg;
    void* arena;
    int64_t local_binding;
    char expected_val[32];
    int step;
    bool pushed;
} migrate_frame_t;

static int64_t dummy_trap_handler(void* ctx, const char* kind, const char* msg, int64_t locked) {
    (void)ctx; (void)kind; (void)msg; (void)locked;
    return KEEL_TRAP_ISOLATE_TASK;
}

static int32_t migrate_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    migrate_frame_t* f = (migrate_frame_t*)h;
    if (h->state == 0) {
        f->arena = keel_arena_create(4096);
        keel_mem_push(f->arena);
        keel_err_mgr_push(dummy_trap_handler, (void*)(uintptr_t)(f->arg.task_id + 100));
        snprintf(f->expected_val, sizeof(f->expected_val), "task-%d", f->arg.task_id);
        keel_str_t val = {0};
        keel_str_value_copy(&val, (const uint8_t*)f->expected_val, strlen(f->expected_val), 0);
        f->local_binding = keel_task_local_push(f->arg.local_key, (int64_t)(uintptr_t)&val);
        f->pushed = true;
        f->step = 0;
        h->state = 1;
    }

    /* Verify every context slot survived potential worker migration */
    if (!keel_carrier_is_coroutine()) atomic_fetch_add(f->arg.errors, 1);
    if (keel_mem_current() != f->arena) atomic_fetch_add(f->arg.errors, 1);
    if (keel_mem_scoped_arena() != f->arena) atomic_fetch_add(f->arg.errors, 1);

    keel_str_t got = {0};
    bool ok = keel_task_local_get(f->arg.local_key, (int64_t)(uintptr_t)&got);
    if (!ok || keel_str_len(got) != strlen(f->expected_val) ||
        memcmp(keel_str_data(&got), f->expected_val, strlen(f->expected_val)) != 0) {
        atomic_fetch_add(f->arg.errors, 1);
    }

    if (f->step < 16) {
        f->step++;
        keel_coro_frame_hdr_t* y = keel_sl_yield_init(ctx, NULL);
        if (y) return KEEL_POLL_TAILCALL;
    }

    if (f->pushed) {
        f->pushed = false;
        keel_task_local_pop(f->local_binding);
        keel_err_mgr_pop();
        keel_mem_pop();
        keel_arena_destroy(f->arena);
        f->arena = NULL;
    }
    atomic_fetch_add(f->arg.completed, 1);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t migrate_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* migrate_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    migrate_arg_t* arg = (migrate_arg_t*)raw_arg;
    uint32_t flags = 0;
    migrate_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "migrate frame alloc failed");
    memset(f, 0, sizeof(*f));
    f->arg = *arg;
    keel_coro_frame_link(ctx, &f->hdr, migrate_resume, migrate_destroy, "migrate_task", sizeof(*f), flags);
    return &f->hdr;
}

static void test_task_ctx_migration_4_workers(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(4, 0);
    require(sched != NULL, "4-worker sched create failed");
    int64_t key = keel_task_local_create();
    _Atomic int completed = 0;
    _Atomic int errors = 0;
    migrate_arg_t args[32];
    for (int i = 0; i < 32; ++i) {
        args[i] = (migrate_arg_t){i, key, &completed, &errors};
        require(keel_sl_sched_spawn_frame(sched, migrate_init, &args[i], NULL) == 0,
                "spawn migrate task %d failed", i);
    }
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "4-worker sched did not drain");
    require(load_atomic_int(&completed) == 32, "expected 32 completed, got %d", load_atomic_int(&completed));
    require(load_atomic_int(&errors) == 0, "expected 0 migration errors, got %d", load_atomic_int(&errors));
    require(keel_mem_scoped_arena() == NULL, "main thread must have zero leaked scoped arena");
    keel_sl_sched_destroy(sched);
}

/* ============================================================
 * 5. Sync Primitives: Comutex, Semaphore, Once, Singleflight, MPMC, Select
 * ============================================================ */

typedef struct {
    keel_comutex_t* mutex;
    keel_semaphore_t* sem;
    _Atomic int* active_in_sem;
    _Atomic int* max_in_sem;
    int* protected_counter;
    _Atomic int* completed;
} sync_worker_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    sync_worker_arg_t arg;
    int32_t wait_st;
    int iter;
} sync_worker_frame_t;

static int32_t sync_worker_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    sync_worker_frame_t* f = (sync_worker_frame_t*)h;
    switch (h->state) {
    case 0:
        h->state = 1;
        if (keel_sl_semaphore_acquire_wait_init(ctx, f->arg.sem, NULL, 0, &f->wait_st))
            return KEEL_POLL_TAILCALL;
        /* fallthrough */
    case 1: {
        require(f->wait_st == KEEL_WAIT_OK, "semaphore acquire failed: %d", f->wait_st);
        int cur = atomic_fetch_add(f->arg.active_in_sem, 1) + 1;
        int prev_max = load_atomic_int(f->arg.max_in_sem);
        while (cur > prev_max && !atomic_compare_exchange_weak(f->arg.max_in_sem, &prev_max, cur)) {}
        h->state = 2;
        if (keel_sl_comutex_lock_init(ctx, f->arg.mutex, NULL, 0, &f->wait_st))
            return KEEL_POLL_TAILCALL;
        /* fallthrough */
    }
    case 2:
        require(f->wait_st == KEEL_WAIT_OK, "comutex lock failed: %d", f->wait_st);
        (*f->arg.protected_counter)++;
        h->state = 3;
        if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
        /* fallthrough */
    case 3:
        (*f->arg.protected_counter)++;
        keel_comutex_unlock(f->arg.mutex);
        atomic_fetch_sub(f->arg.active_in_sem, 1);
        keel_semaphore_release(f->arg.sem);
        f->iter++;
        if (f->iter < 4) {
            h->state = 0;
            return KEEL_POLL_TAILCALL;
        }
        atomic_fetch_add(f->arg.completed, 1);
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    return KEEL_POLL_READY;
}

static int32_t sync_worker_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* sync_worker_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    sync_worker_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->arg = *(sync_worker_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, sync_worker_resume, sync_worker_destroy, "sync_worker", sizeof(*f), flags);
    return &f->hdr;
}

static void test_comutex_and_semaphore(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(4, 0);
    keel_comutex_t mutex;
    keel_semaphore_t sem;
    keel_comutex_init(&mutex);
    keel_semaphore_init(&sem, 2);
    _Atomic int active_in_sem = 0;
    _Atomic int max_in_sem = 0;
    int protected_counter = 0;
    _Atomic int completed = 0;
    sync_worker_arg_t arg = {&mutex, &sem, &active_in_sem, &max_in_sem, &protected_counter, &completed};
    for (int i = 0; i < 8; ++i) {
        require(keel_sl_sched_spawn_frame(sched, sync_worker_init, &arg, NULL) == 0, "spawn sync_worker");
    }
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "sync sched drain");
    require(load_atomic_int(&completed) == 8, "all 8 workers done");
    require(protected_counter == 8 * 4 * 2, "comutex mutual exclusion mismatch: %d", protected_counter);
    require(load_atomic_int(&max_in_sem) <= 2, "semaphore permit bound violated: %d", load_atomic_int(&max_in_sem));
    keel_sl_sched_destroy(sched);
}

/* Once + Singleflight suspending leader tests */
typedef struct {
    keel_once_t* once;
    keel_singleflight_t* sf;
    _Atomic int* once_leaders;
    _Atomic int* sf_leaders;
    _Atomic int* sf_shared_hits;
    _Atomic int* completed;
} once_sf_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    once_sf_arg_t arg;
    int32_t st;
    void* sf_token;
    int64_t sf_val;
    bool sf_shared;
} once_sf_frame_t;

static int32_t once_sf_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    once_sf_frame_t* f = (once_sf_frame_t*)h;
    switch (h->state) {
    case 0:
        h->state = 1;
        if (keel_sl_once_begin_init(ctx, f->arg.once, NULL, 0, &f->st))
            return KEEL_POLL_TAILCALL;
        /* fallthrough */
    case 1:
        if (f->st == 7) { /* ONCE_LEADER */
            atomic_fetch_add(f->arg.once_leaders, 1);
            h->state = 2;
            if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
        } else {
            require(f->st == KEEL_WAIT_OK, "once waiter expected READY, got %d", f->st);
            h->state = 3;
            return KEEL_POLL_TAILCALL;
        }
        /* fallthrough */
    case 2:
        keel_once_commit(f->arg.once, true);
        /* fallthrough */
    case 3:
        h->state = 4;
        if (keel_sl_singleflight_begin_init(ctx, f->arg.sf, 777, true, NULL, 0,
                                            &f->sf_token, &f->sf_val, &f->sf_shared, &f->st))
            return KEEL_POLL_TAILCALL;
        /* fallthrough */
    case 4:
        if (f->st == 7) { /* ONCE_LEADER */
            atomic_fetch_add(f->arg.sf_leaders, 1);
            h->state = 5;
            if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
        } else {
            require(f->st == KEEL_WAIT_OK, "singleflight waiter failed: %d", f->st);
            require(f->sf_val == 4242 && f->sf_shared, "singleflight shared value mismatch: %" PRId64, f->sf_val);
            atomic_fetch_add(f->arg.sf_shared_hits, 1);
            goto done;
        }
        /* fallthrough */
    case 5:
        keel_singleflight_commit(f->sf_token, f->arg.sf, 4242, true);
        f->sf_token = NULL;
    done:
        atomic_fetch_add(f->arg.completed, 1);
        h->resume_fn = NULL;
        h->state = 0xFFFFFFFFu;
        h->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    return KEEL_POLL_READY;
}

static int32_t once_sf_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* once_sf_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    once_sf_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->arg = *(once_sf_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, once_sf_resume, once_sf_destroy, "once_sf", sizeof(*f), flags);
    return &f->hdr;
}

static void test_once_and_singleflight(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(4, 0);
    keel_once_t once;
    keel_singleflight_t sf;
    keel_once_init(&once);
    keel_singleflight_init(&sf);
    _Atomic int once_leaders = 0, sf_leaders = 0, sf_shared_hits = 0, completed = 0;
    once_sf_arg_t arg = {&once, &sf, &once_leaders, &sf_leaders, &sf_shared_hits, &completed};
    for (int i = 0; i < 8; ++i) {
        require(keel_sl_sched_spawn_frame(sched, once_sf_init, &arg, NULL) == 0, "spawn once_sf");
    }
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "once_sf sched drain");
    require(load_atomic_int(&completed) == 8, "all 8 once_sf done");
    require(load_atomic_int(&once_leaders) == 1, "exactly 1 once leader expected, got %d", load_atomic_int(&once_leaders));
    require(load_atomic_int(&sf_leaders) == 1, "exactly 1 singleflight leader expected, got %d", load_atomic_int(&sf_leaders));
    require(load_atomic_int(&sf_shared_hits) == 7, "expected 7 singleflight shared hits, got %d", load_atomic_int(&sf_shared_hits));
    keel_sl_sched_destroy(sched);
}

/* MPMC channel + 12-arm Select (> 8 arms stored in TaskFrameArena) */
typedef struct {
    keel_mpmc_chan_t** chans;
    size_t count;
    size_t winner;
    int64_t values[12];
    int32_t status;
} select12_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    select12_arg_t* arg;
    keel_select_arm_t arms[12];
} select12_frame_t;

static int32_t select12_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    select12_frame_t* f = (select12_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        for (size_t i = 0; i < f->arg->count; ++i) {
            f->arms[i] = (keel_select_arm_t){
                .kind = KEEL_SELECT_RECV,
                .as.recv = { f->arg->chans[i], &f->arg->values[i] },
            };
        }
        if (keel_sl_select_wait_init(ctx, f->arms, f->arg->count, NULL, 0,
                                     &f->arg->winner, &f->arg->status))
            return KEEL_POLL_TAILCALL;
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t select12_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* select12_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    select12_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->arg = (select12_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, select12_resume, select12_destroy, "select12", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_mpmc_chan_t* ch;
    int64_t val;
    int32_t status;
} delayed_send_arg_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    delayed_send_arg_t* arg;
    int32_t sleep_st;
} delayed_send_frame_t;

static int32_t delayed_send_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    delayed_send_frame_t* f = (delayed_send_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        if (keel_sl_sleep_init(ctx, 5 * 1000 * 1000, &f->sleep_st)) return KEEL_POLL_TAILCALL;
    }
    if (h->state == 1) {
        h->state = 2;
        if (keel_sl_mpmc_chan_send_wait_init(ctx, f->arg->ch, f->arg->val, NULL, 0, &f->arg->status))
            return KEEL_POLL_TAILCALL;
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t delayed_send_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* delayed_send_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    delayed_send_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->arg = (delayed_send_arg_t*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, delayed_send_resume, delayed_send_destroy, "delayed_send", sizeof(*f), flags);
    return &f->hdr;
}

static void test_mpmc_and_select12(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    keel_mpmc_chan_t* chans[12];
    for (int i = 0; i < 12; ++i) {
        chans[i] = keel_mpmc_chan_create(0); /* unbuffered rendezvous! */
        require(chans[i] != NULL, "chan %d create", i);
    }
    select12_arg_t sarg = {.chans = chans, .count = 12, .winner = 999, .status = 0};
    delayed_send_arg_t darg = {.ch = chans[9], .val = 9009, .status = 0};

    require(keel_sl_sched_spawn_frame(sched, select12_init, &sarg, NULL) == 0, "spawn select12");
    require(keel_sl_sched_spawn_frame(sched, delayed_send_init, &darg, NULL) == 0, "spawn sender");
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "select12 sched drain");
    require(sarg.status == KEEL_WAIT_OK && darg.status == KEEL_WAIT_OK,
            "select12 status=%d send status=%d", sarg.status, darg.status);
    require(sarg.winner == 9, "expected winner 9, got %zu", sarg.winner);
    require(sarg.values[9] == 9009, "expected 9009, got %" PRId64, sarg.values[9]);

    for (int i = 0; i < 12; ++i) keel_mpmc_chan_destroy(chans[i]);
    keel_sl_sched_destroy(sched);
}

/* ============================================================
 * 6. Non-Blocking Stackless TCP + Reactor + HTTP + Offload + VScope
 * ============================================================ */

typedef struct {
    int64_t listener_fd;
    int64_t port;
    char server_received[64];
    char client_received[64];
    int64_t server_bytes;
    int64_t client_bytes;
} tcp_test_ctx_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    tcp_test_ctx_t* t;
    int64_t conn_fd;
    int64_t io_res;
    int64_t wire;
    int32_t wait_st;
    bool is_server;
} tcp_coro_frame_t;

static int32_t tcp_coro_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    tcp_coro_frame_t* f = (tcp_coro_frame_t*)h;
    if (f->is_server) {
        switch (h->state) {
        case 0:
            h->state = 1;
            if (keel_sl_tcp_accept_init(ctx, f->t->listener_fd, &f->conn_fd))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 1:
            require(f->conn_fd >= 0, "tcp_accept failed");
            f->wire = keel_http_wire_open(f->conn_fd, 0, "127.0.0.1");
            require(f->wire != 0, "http_wire_open failed");
            h->state = 2;
            if (keel_sl_http_wire_wait_readable_init(ctx, f->wire, &f->wait_st))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 2:
            require(f->wait_st == 1, "http_wire_wait_readable failed: %d", f->wait_st);
            h->state = 3;
            if (keel_sl_http_wire_scan_begin_init(ctx, f->wire, 0, 4096, &f->io_res))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 3: {
            require(f->io_res >= 12, "http scan_begin expected >=12 bytes, got %" PRId64, f->io_res);
            const char* req = keel_http_wire_scan_take(f->wire, f->io_res);
            size_t n = strlen(req);
            if (n >= sizeof(f->t->server_received)) n = sizeof(f->t->server_received) - 1;
            memcpy(f->t->server_received, req, n);
            f->t->server_received[n] = '\0';
            f->t->server_bytes = (int64_t)n;
            h->state = 4;
            if (keel_sl_http_wire_send_parts_init(ctx, f->wire, "HTTP/1.1 200 OK\r\n\r\n", 19,
                                                  "PONG-M23", 8, &f->io_res))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        }
        case 4:
            require(f->io_res == 27, "http send_parts expected 27, got %" PRId64, f->io_res);
            keel_http_wire_destroy(f->wire);
            keel_tcp_close(f->conn_fd);
            break;
        }
    } else {
        switch (h->state) {
        case 0:
            h->state = 1;
            if (keel_sl_tcp_connect_loopback_init(ctx, f->t->port, &f->conn_fd))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 1:
            require(f->conn_fd >= 0, "tcp_connect failed");
            h->state = 2;
            if (keel_sl_tcp_send_str_init(ctx, f->conn_fd, "GET /m23 HTTP/1.1\r\n\r\n", &f->io_res))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 2:
            require(f->io_res == 21, "tcp_send_str expected 21, got %" PRId64, f->io_res);
            h->state = 3;
            if (keel_sl_tcp_recv_bytes_init(ctx, f->conn_fd, f->t->client_received, 27, 0, &f->io_res))
                return KEEL_POLL_TAILCALL;
            /* fallthrough */
        case 3:
            require(f->io_res > 0, "tcp_recv_bytes failed: %" PRId64, f->io_res);
            f->t->client_bytes = f->io_res;
            f->t->client_received[f->io_res] = '\0';
            keel_tcp_close(f->conn_fd);
            break;
        }
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t tcp_coro_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* tcp_server_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    tcp_coro_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->t = (tcp_test_ctx_t*)raw_arg;
    f->conn_fd = -1;
    f->is_server = true;
    keel_coro_frame_link(ctx, &f->hdr, tcp_coro_resume, tcp_coro_destroy, "tcp_server", sizeof(*f), flags);
    return &f->hdr;
}

static keel_coro_frame_hdr_t* tcp_client_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    tcp_coro_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->t = (tcp_test_ctx_t*)raw_arg;
    f->conn_fd = -1;
    f->is_server = false;
    keel_coro_frame_link(ctx, &f->hdr, tcp_coro_resume, tcp_coro_destroy, "tcp_client", sizeof(*f), flags);
    return &f->hdr;
}

static void test_tcp_http_reactor_stackless(void) {
    keel_sl_sched_t* sched = keel_sl_sched_create(2, 0);
    int64_t listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "tcp_listen_loopback failed");
    int64_t port = keel_tcp_local_port(listener);
    require(port > 0, "tcp_local_port failed");

    tcp_test_ctx_t t = {.listener_fd = listener, .port = port};
    require(keel_sl_sched_spawn_frame(sched, tcp_server_init, &t, NULL) == 0, "spawn tcp server");
    require(keel_sl_sched_spawn_frame(sched, tcp_client_init, &t, NULL) == 0, "spawn tcp client");
    require(keel_sl_sched_wait_idle(sched, 0) == 1, "tcp/http sched drain");
    require(strstr(t.server_received, "GET /m23") != NULL, "server got: '%s'", t.server_received);
    require(strstr(t.client_received, "200 OK") != NULL, "client got: '%s'", t.client_received);

    keel_tcp_close(listener);
    keel_sl_sched_destroy(sched);
}

/* Offload + VScope + Reactor Sleep */
static int64_t offload_work_fn(void* arg) {
    int64_t x = (int64_t)(uintptr_t)arg;
    return x * 10 + 7;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t offload_val;
    int32_t sleep_st;
    int64_t* out;
} offload_sleep_frame_t;

static int32_t offload_sleep_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    offload_sleep_frame_t* f = (offload_sleep_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        if (keel_sl_reactor_sleep_init(ctx, NULL, 2u * 1000u * 1000u, NULL, &f->sleep_st))
            return KEEL_POLL_TAILCALL;
    }
    if (h->state == 1) {
        require(f->sleep_st == 0, "reactor_sleep failed: %d", f->sleep_st);
        h->state = 2;
        if (keel_sl_ffi_offload_blocking_init(ctx, offload_work_fn, (void*)(uintptr_t)41, &f->offload_val))
            return KEEL_POLL_TAILCALL;
    }
    if (f->out) *f->out = f->offload_val;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t offload_sleep_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* offload_sleep_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)arg;
    uint32_t flags = 0;
    offload_sleep_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->out = (int64_t*)out;
    keel_coro_frame_link(ctx, &f->hdr, offload_sleep_resume, offload_sleep_destroy,
                         "offload_sleep", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int64_t scope;
    int32_t join_st;
    int32_t* out;
} vscope_joiner_frame_t;

static int32_t vscope_joiner_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    vscope_joiner_frame_t* f = (vscope_joiner_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        if (keel_sl_vscope_join_init(ctx, f->scope, &f->join_st))
            return KEEL_POLL_TAILCALL;
    }
    if (f->out) *f->out = f->join_st;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t vscope_joiner_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* vscope_joiner_init(keel_task_ctx_t* ctx, void* arg, void* out) {
    uint32_t flags = 0;
    vscope_joiner_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    memset(f, 0, sizeof(*f));
    f->scope = (int64_t)(uintptr_t)arg;
    f->out = (int32_t*)out;
    keel_coro_frame_link(ctx, &f->hdr, vscope_joiner_resume, vscope_joiner_destroy,
                         "vscope_joiner", sizeof(*f), flags);
    return &f->hdr;
}

static void test_offload_and_vscope_stackless(void) {
    /* Sync dual-entry block_on_init over reactor_sleep + offload */
    int64_t val = 0;
    keel_sl_block_on_init(offload_sleep_init, NULL, &val);
    require(val == 417, "block_on offload expected 417, got %" PRId64, val);

    /* VThread manager + VScope stackless spawn & non-blocking join */
    int64_t mgr = keel_vthread_isolated_create(2, 0);
    require(mgr > 0, "vthread manager create failed");
    int64_t scope = keel_vthread_scope_create(mgr, 0);
    require(scope > 0, "vscope create failed");

    int64_t results[4] = {0};
    for (int i = 0; i < 4; ++i) {
        require(keel_vscope_spawn_stackless(scope, offload_sleep_init, NULL, &results[i]) == 0,
                "vscope_spawn_stackless %d failed", i);
    }
    int32_t join_st = -99;
    keel_sl_block_on_init(vscope_joiner_init, (void*)(uintptr_t)scope, &join_st);
    require(join_st == 0, "vscope join failed: %d", join_st);
    for (int i = 0; i < 4; ++i) {
        require(results[i] == 417, "vscope child %d expected 417, got %" PRId64, i, results[i]);
    }
    keel_vthread_scope_destroy(scope);
    keel_vthread_destroy(mgr);
}


/* ============================================================
 * 7. Cancellation & Ownership Regressions (Offload, TCP Connect, WaitOp, Singleflight)
 * ============================================================ */

static void spin_brief_ns(uint64_t ns) {
    uint64_t end = keel_monotonic_now_ns() + ns;
    while (keel_monotonic_now_ns() < end) {
        keel_wait_spin_yield();
    }
}

typedef struct {
    _Atomic uint32_t magic;
    _Atomic int entered;
    _Atomic int finished;
    _Atomic int32_t last_status;
    uint64_t hold_ns;
} offload_notify_probe_t;

static void offload_probe_notify_cb(void* arg, int32_t status) {
    offload_notify_probe_t* p = (offload_notify_probe_t*)arg;
    const uint32_t magic_before = load_atomic_u32(&p->magic);
    require(magic_before == 0x5A5A1234u, "notify_ctx poisoned before callback");
    atomic_store(&p->entered, 1);
    if (p->hold_ns > 0) spin_brief_ns(p->hold_ns);
    const uint32_t magic_during = load_atomic_u32(&p->magic);
    require(magic_during == 0x5A5A1234u, "notify_ctx freed/poisoned during callback");
    atomic_store(&p->last_status, status);
    atomic_store(&p->finished, 1);
}

static int64_t offload_fast_42(void* arg) {
    (void)arg;
    return 42;
}

typedef struct {
    _Atomic int started;
    _Atomic int allow_finish;
    _Atomic int exited;
} offload_gate_t;

static int64_t offload_gated_worker(void* arg) {
    offload_gate_t* g = (offload_gate_t*)arg;
    atomic_store(&g->started, 1);
    while (load_atomic_int(&g->allow_finish) == 0) {
        keel_wait_spin_yield();
    }
    atomic_store(&g->exited, 1);
    return 111;
}

static int64_t offload_should_not_run(void* arg) {
    _Atomic int* ran = (_Atomic int*)arg;
    atomic_fetch_add(ran, 1);
    return -1;
}

static void test_offload_async_notify_and_cancel_lifecycle(void) {
    keel_offload_pool_t* pool = keel_offload_pool_create(1, 4);
    require(pool != NULL, "offload pool create failed");

    /* 1. Rapid poll/release interleaved with in-flight notify callback. */
    for (int i = 0; i < 8; ++i) {
        offload_notify_probe_t* probe = calloc(1, sizeof(*probe));
        require(probe != NULL, "probe alloc failed");
        atomic_init(&probe->magic, 0x5A5A1234u);
        probe->hold_ns = 1000u * 1000u; /* 1ms overlap window */

        void* job = NULL;
        int32_t arm_st = kova_offload_arm_async(pool, (void*)(uintptr_t)offload_fast_42, NULL,
                                                NULL, true, offload_probe_notify_cb, probe, &job);
        require(arm_st == 0 && job != NULL, "arm fast job failed: %d", arm_st);

        int32_t st = -1;
        int64_t res = 0;
        while (!kova_offload_poll_async(job, &st, &res)) {
            keel_wait_spin_yield();
        }
        kova_offload_release_async(job);
        const int callback_finished = load_atomic_int(&probe->finished);
        require(callback_finished == 1,
                "release_async returned before notify_cb finished (iter %d)", i);
        const int callback_status = load_atomic_int(&probe->last_status);
        require(callback_status == 0 && st == 0 && res == 42,
                "unexpected fast job outcome: cb=%d st=%d res=%" PRId64,
                callback_status, st, res);
        atomic_store(&probe->magic, 0xDEADBEEFu);
        free(probe);
    }

    /* 2. QUEUED cancellation (via cancel subscription + direct release) and RUNNING detach. */
    offload_gate_t gate_a;
    atomic_init(&gate_a.started, 0);
    atomic_init(&gate_a.allow_finish, 0);
    atomic_init(&gate_a.exited, 0);
    offload_notify_probe_t probe_a;
    memset(&probe_a, 0, sizeof(probe_a));
    atomic_init(&probe_a.magic, 0x5A5A1234u);

    void* job_a = NULL;
    require(kova_offload_arm_async(pool, (void*)(uintptr_t)offload_gated_worker, &gate_a,
                                   NULL, true, offload_probe_notify_cb, &probe_a, &job_a) == 0 &&
                job_a != NULL,
            "arm gated job_a failed");
    while (load_atomic_int(&gate_a.started) == 0) {
        keel_wait_spin_yield();
    }

    /* Job B: QUEUED and canceled through cancel subscription. */
    keel_cancel_state_t cancel_b;
    keel_cancel_init(&cancel_b, NULL, 0);
    _Atomic int ran_b = 0;
    offload_notify_probe_t probe_b;
    memset(&probe_b, 0, sizeof(probe_b));
    atomic_init(&probe_b.magic, 0x5A5A1234u);
    probe_b.hold_ns = 500u * 1000u;

    void* job_b = NULL;
    require(kova_offload_arm_async(pool, (void*)(uintptr_t)offload_should_not_run, &ran_b,
                                   &cancel_b, true, offload_probe_notify_cb, &probe_b, &job_b) == 0 &&
                job_b != NULL,
            "arm queued job_b failed");
    keel_cancel_trigger(&cancel_b);
    int32_t st_b = -1;
    int64_t res_b = 0;
    while (!kova_offload_poll_async(job_b, &st_b, &res_b)) {
        keel_wait_spin_yield();
    }
    kova_offload_release_async(job_b);
    const int callback_b_finished = load_atomic_int(&probe_b.finished);
    const int callback_b_status = load_atomic_int(&probe_b.last_status);
    require(st_b == 4 && callback_b_finished == 1 && callback_b_status == 4,
            "queued cancel job_b status mismatch: st=%d cb=%d", st_b, callback_b_status);
    const int ran_b_count = load_atomic_int(&ran_b);
    require(ran_b_count == 0, "queued canceled job_b must not run");

    /* Job C: QUEUED and released directly. */
    _Atomic int ran_c = 0;
    offload_notify_probe_t probe_c;
    memset(&probe_c, 0, sizeof(probe_c));
    atomic_init(&probe_c.magic, 0x5A5A1234u);
    void* job_c = NULL;
    require(kova_offload_arm_async(pool, (void*)(uintptr_t)offload_should_not_run, &ran_c,
                                   NULL, true, offload_probe_notify_cb, &probe_c, &job_c) == 0 &&
                job_c != NULL,
            "arm queued job_c failed");
    kova_offload_release_async(job_c);
    const int ran_c_count = load_atomic_int(&ran_c);
    const int callback_c_entered = load_atomic_int(&probe_c.entered);
    require(ran_c_count == 0 && callback_c_entered == 0,
            "released queued job_c must not run or notify");

    /* Job A: release while RUNNING -> detached without blocking; pool_destroy drains it. */
    kova_offload_release_async(job_a);
    const int gate_a_exited_before = load_atomic_int(&gate_a.exited);
    const int callback_a_entered = load_atomic_int(&probe_a.entered);
    require(gate_a_exited_before == 0 && callback_a_entered == 0,
            "detached RUNNING job_a must not block release or invoke notify");
    atomic_store(&gate_a.allow_finish, 1);
    keel_offload_pool_destroy(pool);
    const int gate_a_exited_after = load_atomic_int(&gate_a.exited);
    const int callback_a_entered_after = load_atomic_int(&probe_a.entered);
    require(gate_a_exited_after == 1 && callback_a_entered_after == 0,
            "detached RUNNING job_a must finish cleanly on pool shutdown without notify");
}


static void test_offload_async_precancel_and_concurrent_lifecycle(void) {
    /* 1. Pre-canceled token negative path (wait_admission false & true). */
    keel_offload_pool_t* pool = keel_offload_pool_create(2, 8);
    require(pool != NULL, "precancel pool create failed");
    keel_cancel_state_t pre_cancel;
    keel_cancel_init(&pre_cancel, NULL, 0);
    keel_cancel_trigger(&pre_cancel);
    for (int wait_adm = 0; wait_adm < 2; ++wait_adm) {
        _Atomic int ran = 0;
        offload_notify_probe_t probe;
        memset(&probe, 0, sizeof(probe));
        atomic_init(&probe.magic, 0x5A5A1234u);
        void* job = (void*)(uintptr_t)0x1;
        int32_t st = kova_offload_arm_async(pool, (void*)(uintptr_t)offload_should_not_run, &ran,
                                            &pre_cancel, wait_adm != 0, offload_probe_notify_cb, &probe, &job);
        require(st == 4 && job == NULL,
                "pre-canceled arm must return IO_CANCELED(4) and NULL job: st=%d job=%p", st, job);
        require(load_atomic_int(&ran) == 0 && load_atomic_int(&probe.entered) == 0,
                "pre-canceled job must not run or invoke notify_cb");
    }
    keel_offload_pool_destroy(pool);

    /* 2. Multi-worker high-frequency submit + poll/release + interleaved cancel (release -> pool_destroy). */
    keel_offload_pool_t* race_pool = keel_offload_pool_create(4, 16);
    require(race_pool != NULL, "race pool create failed");
    for (int i = 0; i < 64; ++i) {
        keel_cancel_state_t c;
        keel_cancel_init(&c, NULL, 0);
        offload_notify_probe_t probe;
        memset(&probe, 0, sizeof(probe));
        atomic_init(&probe.magic, 0x5A5A1234u);
        void* job = NULL;
        int32_t arm_st = kova_offload_arm_async(race_pool, (void*)(uintptr_t)offload_fast_42, NULL,
                                                &c, true, offload_probe_notify_cb, &probe, &job);
        require(arm_st == 0 && job != NULL, "race arm failed at iter %d: %d", i, arm_st);
        if ((i & 1) != 0) {
            keel_cancel_trigger(&c);
        }
        int32_t st = -1;
        int64_t res = 0;
        while (!kova_offload_poll_async(job, &st, &res)) {
            keel_wait_spin_yield();
        }
        kova_offload_release_async(job);
        require(st == 0 || st == 4, "unexpected race status at iter %d: %d", i, st);
        if (st == 0) {
            require(res == 42, "unexpected race result at iter %d: %" PRId64, i, res);
        }
    }
    keel_offload_pool_destroy(race_pool);

    /* 3. Pool destroy draining active detached job (pool_destroy waits for active job). */
    keel_offload_pool_t* drain_pool = keel_offload_pool_create(2, 4);
    require(drain_pool != NULL, "drain pool create failed");
    offload_gate_t gate;
    atomic_init(&gate.started, 0);
    atomic_init(&gate.allow_finish, 0);
    atomic_init(&gate.exited, 0);
    offload_notify_probe_t probe_d;
    memset(&probe_d, 0, sizeof(probe_d));
    atomic_init(&probe_d.magic, 0x5A5A1234u);
    void* active_job = NULL;
    require(kova_offload_arm_async(drain_pool, (void*)(uintptr_t)offload_gated_worker, &gate,
                                   NULL, true, offload_probe_notify_cb, &probe_d, &active_job) == 0 &&
                active_job != NULL,
            "drain active arm failed");
    while (load_atomic_int(&gate.started) == 0) {
        keel_wait_spin_yield();
    }
    kova_offload_release_async(active_job);
    atomic_store(&gate.allow_finish, 1);
    keel_offload_pool_destroy(drain_pool);
    require(load_atomic_int(&gate.exited) == 1, "pool_destroy must wait for active job");
}

typedef struct {
    int64_t port;
    int64_t* out_fd;
} connect_addr_test_arg_t;

static keel_coro_frame_hdr_t* connect_addr_test_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    connect_addr_test_arg_t* a = (connect_addr_test_arg_t*)raw_arg;
    return keel_sl_tcp_connect_addr_init(ctx, "127.0.0.1", a->port, a->out_fd);
}

static void test_tcp_connect_addr_detached_and_cancel_ownership(void) {
    int64_t listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "tcp_listen_loopback failed");
    int64_t port = keel_tcp_local_port(listener);
    require(port > 0, "tcp_local_port failed");

    /* Normal connect_addr transfers fd ownership to caller. */
    int64_t conn_fd = -1;
    connect_addr_test_arg_t arg = {.port = port, .out_fd = &conn_fd};
    keel_sl_block_on_init(connect_addr_test_init, &arg, NULL);
    require(conn_fd >= 0, "normal tcp_connect_addr failed");
    int64_t accepted = keel_tcp_accept(listener);
    require(accepted >= 0, "accept for normal tcp_connect_addr failed");
    keel_tcp_close(accepted);
    keel_tcp_close(conn_fd);

    /* Canceled / detached connect_addr must preserve arg lifetime and close undelivered fds. */
    for (int i = 0; i < 8; ++i) {
        keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
        require(ctx != NULL, "ctx create failed");
        int64_t out_fd = -99;
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_connect_addr_init(ctx, "127.0.0.1", port, &out_fd);
        if (frame) {
            if ((i & 1) != 0) {
                (void)keel_sl_trampoline_run(ctx);
            }
            require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY,
                    "tcp_connect_addr cancel must complete immediately");
        } else if (out_fd >= 0) {
            keel_tcp_close(out_fd);
        }
        keel_task_ctx_free(ctx);
    }

    /* Drain any loopback sockets accepted from detached background connects. */
    spin_brief_ns(10u * 1000u * 1000u);
    for (;;) {
        int64_t peer = kova_tcp_step_accept(listener);
        if (peer < 0) break;
        keel_tcp_close(peer);
    }
    keel_tcp_close(listener);
}

/* Manually driven contexts have no scheduler waker. Supply the same
 * wait target as block_on so registrations can park before cancellation. */
static keel_task_ctx_t* create_wait_ctx(void) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    keel_sl_sync_wait_t* sw = calloc(1, sizeof(*sw));
    require(ctx && sw && keel_os_mutex_init(&sw->gate) && keel_os_cond_init(&sw->cond),
            "wait context setup failed");
    atomic_init(&sw->refs, 1);
    ctx->sync_wait = sw;
    ctx->is_sync_block_on = 1;
    return ctx;
}

static void free_wait_ctx(keel_task_ctx_t* ctx) {
    keel_carrier_waker_t waker = kova_sl_ctx_waker(ctx);
    keel_task_ctx_free(ctx);
    keel_waker_release(waker);
}

static void test_waitop_and_select_destroy_under_foreign_tls(void) {
    keel_task_ctx_t* ctx_a = create_wait_ctx();
    keel_task_ctx_t* ctx_b = create_wait_ctx();

    /* 1. WaitOp frame destroyed while TLS points to a different task ctx. */
    keel_comutex_t mutex;
    keel_comutex_init(&mutex);
    require(keel_comutex_try_lock(&mutex), "comutex initial lock failed");

    int32_t wait_st = -1;
    keel_coro_frame_hdr_t* wf = keel_sl_comutex_lock_init(ctx_a, &mutex, NULL, 0, &wait_st);
    require(wf != NULL, "expected pending comutex frame");
    require(keel_sl_trampoline_run(ctx_a) == KEEL_POLL_PENDING, "expected comutex park");

    keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx_b);
    require(keel_sl_trampoline_cancel(ctx_a) == KEEL_POLL_READY,
            "waitop cancel under foreign TLS must succeed");
    keel_sl_swap_ctx(prev);

    keel_comutex_unlock(&mutex);
    require(keel_comutex_try_lock(&mutex), "comutex must be cleanly unlocked after foreign-TLS cancel");
    keel_comutex_unlock(&mutex);

    /* 2. Select frame destroyed while TLS is NULL. */
    keel_mpmc_chan_t* ch = keel_mpmc_chan_create(0);
    require(ch != NULL, "mpmc chan create failed");
    int64_t recv_val = 0;
    keel_select_arm_t arm = {
        .kind = KEEL_SELECT_RECV,
        .as.recv = {ch, &recv_val},
    };
    size_t winner = 99;
    int32_t sel_st = -1;
    keel_coro_frame_hdr_t* sf = keel_sl_select_wait_init(ctx_a, &arm, 1, NULL, 0, &winner, &sel_st);
    require(sf != NULL, "expected pending select frame");
    require(keel_sl_trampoline_run(ctx_a) == KEEL_POLL_PENDING, "expected select park");

    prev = keel_sl_swap_ctx(NULL);
    require(keel_sl_trampoline_cancel(ctx_a) == KEEL_POLL_READY,
            "select cancel under NULL TLS must succeed");
    keel_sl_swap_ctx(prev);

    keel_mpmc_chan_destroy(ch);
    free_wait_ctx(ctx_b);
    free_wait_ctx(ctx_a);
}

static void test_singleflight_promoted_leader_cancel_and_reuse(void) {
    keel_singleflight_t sf;
    keel_singleflight_init(&sf);

    keel_task_ctx_t* ctx1 = create_wait_ctx();
    keel_task_ctx_t* ctx2 = create_wait_ctx();
    keel_task_ctx_t* ctx3 = create_wait_ctx();

    /* Scenario A: Leader 1 abandons -> Waiter 2 promoted to Leader -> canceled before resume ->
     * subsequent Request 3 on the same key must cleanly become Leader and commit. */
    void* tok1 = NULL;
    int64_t val1 = 0;
    bool shared1 = false;
    int32_t st1 = 0;
    keel_coro_frame_hdr_t* f1 = keel_sl_singleflight_begin_init(
        ctx1, &sf, 999, false, NULL, 0, &tok1, &val1, &shared1, &st1);
    require(f1 == NULL && st1 == 7 && tok1 != NULL,
            "ctx1 expected immediate leader: st=%d", st1);

    void* tok2 = NULL;
    int64_t val2 = 0;
    bool shared2 = false;
    int32_t st2 = 0;
    keel_coro_frame_hdr_t* f2 = keel_sl_singleflight_begin_init(
        ctx2, &sf, 999, false, NULL, 0, &tok2, &val2, &shared2, &st2);
    require(f2 != NULL, "ctx2 expected pending singleflight waiter");
    require(keel_sl_trampoline_run(ctx2) == KEEL_POLL_PENDING, "ctx2 expected park");

    /* Leader 1 abandons: ctx2 is now promoted to Leader inside the table before resuming. */
    keel_singleflight_commit(tok1, &sf, 0, false);
    tok1 = NULL;

    /* Cancel promoted ctx2 before resume under NULL TLS; must unlink via abandon protocol. */
    keel_task_ctx_t* prev = keel_sl_swap_ctx(NULL);
    require(keel_sl_trampoline_cancel(ctx2) == KEEL_POLL_READY,
            "cancel promoted singleflight leader failed");
    keel_sl_swap_ctx(prev);

    /* Subsequent request on key 999 must succeed without seeing a dangling FlightCall. */
    void* tok3 = NULL;
    int64_t val3 = 0;
    bool shared3 = false;
    int32_t st3 = 0;
    keel_coro_frame_hdr_t* f3 = keel_sl_singleflight_begin_init(
        ctx3, &sf, 999, false, NULL, 0, &tok3, &val3, &shared3, &st3);
    require(f3 == NULL && st3 == 7 && tok3 != NULL,
            "ctx3 expected immediate leader after promoted cancel: st=%d", st3);
    keel_singleflight_commit(tok3, &sf, 1337, true);

    /* Scenario B: Normal waiter cancel + post-publish shared-value waiter cancel (no double free). */
    tok1 = NULL;
    st1 = 0;
    f1 = keel_sl_singleflight_begin_init(
        ctx1, &sf, 1000, false, NULL, 0, &tok1, &val1, &shared1, &st1);
    require(f1 == NULL && st1 == 7 && tok1 != NULL, "ctx1 key 1000 leader failed");

    f2 = keel_sl_singleflight_begin_init(
        ctx2, &sf, 1000, false, NULL, 0, &tok2, &val2, &shared2, &st2);
    require(f2 != NULL && keel_sl_trampoline_run(ctx2) == KEEL_POLL_PENDING, "ctx2 key 1000 park");
    require(keel_sl_trampoline_cancel(ctx2) == KEEL_POLL_READY, "ctx2 normal cancel failed");

    f3 = keel_sl_singleflight_begin_init(
        ctx3, &sf, 1000, false, NULL, 0, &tok3, &val3, &shared3, &st3);
    require(f3 != NULL && keel_sl_trampoline_run(ctx3) == KEEL_POLL_PENDING, "ctx3 key 1000 park");
    keel_singleflight_commit(tok1, &sf, 2026, true);
    /* ctx3 already received shared value; canceling before resume must free once cleanly. */
    require(keel_sl_trampoline_cancel(ctx3) == KEEL_POLL_READY, "ctx3 shared-value cancel failed");

    free_wait_ctx(ctx3);
    free_wait_ctx(ctx2);
    free_wait_ctx(ctx1);
}


typedef struct {
    keel_coro_frame_hdr_t hdr;
    int* resume_calls;
    int* destroy_calls;
    bool pending_destroy_once;
    bool pause_on_resume;
} cancel_resume_frame_t;

static int32_t cancel_resume_frame_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    cancel_resume_frame_t* f = (cancel_resume_frame_t*)h;
    require(ctx->active_frame == h && ctx->frame_head == &h->async_hdr,
            "active_frame/frame_head mismatch during resume");
    if (f->resume_calls) (*f->resume_calls)++;
    if (f->pause_on_resume) {
        f->pause_on_resume = false;
        return KEEL_POLL_PENDING;
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t cancel_resume_frame_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    cancel_resume_frame_t* f = (cancel_resume_frame_t*)h;
    require(ctx->active_frame == h && ctx->frame_head == &h->async_hdr,
            "active_frame/frame_head mismatch during destroy");
    if (f->destroy_calls) (*f->destroy_calls)++;
    if (f->pending_destroy_once) {
        f->pending_destroy_once = false;
        return KEEL_POLL_PENDING;
    }
    const size_t frame_size = h->async_hdr.frame_size;
    const uint32_t flags = h->flags;
    /* Poison before free so any post-destroy read in trampoline fails even on arena slabs. */
    memset(f, 0xA5, sizeof(*f));
    keel_task_frame_free(ctx, f, frame_size, flags);
    return KEEL_POLL_READY;
}

static void run_two_level_pending_cancel_case(bool use_heap_fallback, bool cancel_parent_too) {
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    require(ctx != NULL, "ctx create failed");

    int parent_resumes = 0;
    int parent_destroys = 0;
    int child_resumes = 0;
    int child_destroys = 0;

    uint32_t parent_flags = use_heap_fallback ? KEEL_CORO_HDR_HEAP_FALLBACK : 0u;
    cancel_resume_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &parent_flags);
    require(parent != NULL, "parent frame alloc failed");
    memset(parent, 0, sizeof(*parent));
    parent->resume_calls = &parent_resumes;
    parent->destroy_calls = &parent_destroys;
    parent->pending_destroy_once = cancel_parent_too;
    parent->pause_on_resume = cancel_parent_too;
    keel_coro_frame_link(ctx, &parent->hdr, cancel_resume_frame_resume, cancel_resume_frame_destroy,
                         "cancel_parent", sizeof(*parent), parent_flags);

    uint32_t child_flags = use_heap_fallback ? KEEL_CORO_HDR_HEAP_FALLBACK : 0u;
    cancel_resume_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &child_flags);
    require(child != NULL, "child frame alloc failed");
    memset(child, 0, sizeof(*child));
    child->resume_calls = &child_resumes;
    child->destroy_calls = &child_destroys;
    child->pending_destroy_once = true;
    keel_coro_frame_link(ctx, &child->hdr, cancel_resume_frame_resume, cancel_resume_frame_destroy,
                         "cancel_child", sizeof(*child), child_flags);

    require(ctx->active_frame == &child->hdr && ctx->frame_head == &child->hdr.async_hdr,
            "initial two-level frame link mismatch");

    /* First cancellation pass: child destroy returns PENDING and retains active frame. */
    require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_PENDING,
            "first child cancel destroy must return PENDING");
    require(child_destroys == 1 && child_resumes == 0,
            "unexpected child counts after pending cancel: d=%d r=%d", child_destroys, child_resumes);
    require(ctx->active_frame == &child->hdr && ctx->frame_head == &child->hdr.async_hdr,
            "PENDING cancel must keep child active");
    require((child->hdr.flags & KEEL_CORO_HDR_CANCELLING) != 0u,
            "PENDING cancel must preserve CANCELLING flag");

    /* Drive trampoline_run: child destroy frees self and returns READY; trampoline must not read child again. */
    if (cancel_parent_too) {
        require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING,
                "parent resume expected PENDING after child cancel completion");
        require(child_destroys == 2 && child_resumes == 0,
                "child must destroy exactly twice without double-free: d=%d r=%d",
                child_destroys, child_resumes);
        require(parent_resumes == 1 && parent_destroys == 0,
                "parent must have resumed once: r=%d d=%d", parent_resumes, parent_destroys);
        require(ctx->active_frame == &parent->hdr && ctx->frame_head == &parent->hdr.async_hdr,
                "trampoline must pop to parent with consistent active_frame/frame_head");

        require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_PENDING,
                "first parent cancel destroy must return PENDING");
        require(parent_destroys == 1, "parent destroy count mismatch: %d", parent_destroys);
        require(ctx->active_frame == &parent->hdr && ctx->frame_head == &parent->hdr.async_hdr,
                "PENDING parent cancel must keep parent active");

        require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
                "second parent cancel destroy via trampoline_run must return READY");
        require(parent_destroys == 2, "parent must destroy exactly twice: %d", parent_destroys);
    } else {
        require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
                "trampoline_run must complete after child cancel + parent completion");
        require(child_destroys == 2 && child_resumes == 0,
                "child must destroy exactly twice without double-free: d=%d r=%d",
                child_destroys, child_resumes);
        require(parent_resumes == 1 && parent_destroys == 1,
                "parent must resume and destroy once: r=%d d=%d", parent_resumes, parent_destroys);
    }

    require(ctx->active_frame == NULL && ctx->frame_head == NULL,
            "completed trampoline must clear active_frame and frame_head");
    keel_task_ctx_free(ctx);
}

static void test_trampoline_run_cancelling_destroy_no_uaf(void) {
    /* Arena allocation path */
    run_two_level_pending_cancel_case(false, false);
    run_two_level_pending_cancel_case(false, true);
    /* Heap fallback allocation path (strictly checked by ASan) */
    run_two_level_pending_cancel_case(true, false);
    run_two_level_pending_cancel_case(true, true);
}

static void test_vscope_record_error_null_and_zero_scope(void) {
    const int64_t baseline = keel_cold_err_live_count();

    /* 1. scope == 0 must return immediately without touching mutex or cancel state. */
    keel_vthread_scope_record_error(0, 0, false);
    keel_vthread_scope_record_error(0, 0, true);
    keel_cold_err_t zero_scope_err = keel_cold_err_new("ZERO_SCOPE_ERR", "ignored on null scope", 1);
    require(zero_scope_err != 0, "zero_scope_err alloc failed");
    keel_vthread_scope_record_error(0, zero_scope_err, true);
    keel_cold_err_free(zero_scope_err);
    require(keel_cold_err_live_count() == baseline,
            "zero scope record leaked cold error: live=%" PRId64 " baseline=%" PRId64,
            keel_cold_err_live_count(), baseline);

    int64_t mgr = keel_vthread_isolated_create(1, 0);
    require(mgr > 0, "vthread manager create failed");

    /* 2. Null error alone (even with fail_fast=true) must not mark failure or cancel scope. */
    {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope > 0, "vscope create failed for null-only case");
        keel_vthread_scope_record_error(scope, 0, true);
        keel_cold_err_t joined = keel_vthread_scope_join_error(scope);
        require(joined == 0, "null-only record_error must not fail or cancel scope, got %" PRId64, joined);
        keel_vthread_scope_destroy(scope);
        require(keel_cold_err_live_count() == baseline, "null-only case leaked cold error");
    }

    /* 3. Sequence e1 -> 0 -> e2 must preserve first/last failure, cause chain order, and single consumption. */
    {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope > 0, "vscope create failed for e1->0->e2");
        keel_cold_err_t e1 = keel_cold_err_new("CHAIN_E1", "first error", 10);
        keel_cold_err_t e2 = keel_cold_err_new("CHAIN_E2", "second error", 20);
        require(e1 != 0 && e2 != 0, "e1/e2 alloc failed");

        keel_vthread_scope_record_error(scope, e1, false);
        keel_vthread_scope_record_error(scope, 0, true);
        keel_vthread_scope_record_error(scope, e2, false);

        keel_cold_err_t joined = keel_vthread_scope_join_error(scope);
        require(joined != 0, "e1->0->e2 join_error returned 0");
        require(keel_cold_err_cause_count(joined) == 2,
                "e1->0->e2 expected 2 causes, got %" PRId64, keel_cold_err_cause_count(joined));
        require(keel_cold_err_has_code(joined, "CHAIN_E1"), "missing CHAIN_E1 in joined chain");
        require(keel_cold_err_has_code(joined, "CHAIN_E2"), "missing CHAIN_E2 in joined chain");
        const char* formatted = keel_cold_err_format_chain(joined);
        require(formatted != NULL, "format_chain returned NULL");
        const char* pos1 = strstr(formatted, "CHAIN_E1");
        const char* pos2 = strstr(formatted, "CHAIN_E2");
        require(pos1 != NULL && pos2 != NULL && pos1 < pos2,
                "cause order broken in formatted chain: '%s'", formatted);

        /* Second join must not re-consume or alias the detached list. */
        keel_cold_err_t second_join = keel_vthread_scope_join_error(scope);
        require(second_join != 0 && second_join != joined,
                "second join_error must not re-return consumed chain");
        require(strcmp(keel_cold_err_code(second_join), "TASK_FAILED") == 0,
                "expected fallback TASK_FAILED on second join, got '%s'",
                keel_cold_err_code(second_join));
        keel_cold_err_free(second_join);

        keel_vthread_scope_destroy(scope);
        keel_cold_err_free(joined);
        require(keel_cold_err_live_count() == baseline, "e1->0->e2 leaked cold error");
    }

    /* 4. Sequence 0 -> e1 must preserve e1 as first/last failure and return it directly. */
    {
        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope > 0, "vscope create failed for 0->e1");
        keel_cold_err_t e1 = keel_cold_err_new("AFTER_NULL_E1", "valid after null", 30);
        require(e1 != 0, "e1 alloc failed");

        keel_vthread_scope_record_error(scope, 0, true);
        keel_vthread_scope_record_error(scope, e1, false);

        keel_cold_err_t joined = keel_vthread_scope_join_error(scope);
        require(joined == e1, "0->e1 expected direct e1 handle, got %" PRId64, joined);
        require(strcmp(keel_cold_err_code(joined), "AFTER_NULL_E1") == 0,
                "0->e1 code mismatch: '%s'", keel_cold_err_code(joined));

        keel_vthread_scope_destroy(scope);
        keel_cold_err_free(joined);
        require(keel_cold_err_live_count() == baseline, "0->e1 leaked cold error");
    }

    /* 5. KOVA_COLD_OOM sentinel remains handled alongside ignored null errors. */
    {
        keel_cold_err_test_fail_alloc(0);
        keel_cold_err_t oom = keel_cold_err_new("OOM_PROBE", "force sentinel", 0);
        keel_cold_err_test_fail_alloc(-1);
        require(oom != 0 && strcmp(keel_cold_err_code(oom), "OUT_OF_MEMORY") == 0,
                "failed to obtain KOVA_COLD_OOM sentinel");

        int64_t scope = keel_vthread_scope_create(mgr, 0);
        require(scope > 0, "vscope create failed for oom+null case");
        keel_cold_err_t e1 = keel_cold_err_new("OOM_MIX_E1", "before oom", 40);
        require(e1 != 0, "OOM_MIX_E1 alloc failed");

        keel_vthread_scope_record_error(scope, 0, true);
        keel_vthread_scope_record_error(scope, e1, false);
        keel_vthread_scope_record_error(scope, 0, false);
        keel_vthread_scope_record_error(scope, oom, false);

        keel_cold_err_t joined = keel_vthread_scope_join_error(scope);
        require(joined != 0, "oom+null join_error returned 0");
        require(keel_cold_err_cause_count(joined) == 2,
                "oom+null expected 2 causes, got %" PRId64, keel_cold_err_cause_count(joined));
        require(keel_cold_err_has_code(joined, "OOM_MIX_E1"), "missing OOM_MIX_E1");
        require(keel_cold_err_has_code(joined, "OUT_OF_MEMORY"), "missing OUT_OF_MEMORY");

        keel_vthread_scope_destroy(scope);
        keel_cold_err_free(joined);
        require(keel_cold_err_live_count() == baseline, "oom+null leaked cold error");
    }

    keel_vthread_destroy(mgr);
}

/* ============================================================
 * 8. Stackless block_on Trap Guard & Isolation Boundary Preservation
 * ============================================================ */

typedef struct {
    int* counter;
    int* order_slot;
    int* seq;
} trap_defer_probe_t;

static void record_trap_defer(void* raw, keel_cleanup_reason_t reason) {
    trap_defer_probe_t* p = (trap_defer_probe_t*)raw;
    require(reason == KEEL_CLEANUP_TRAP, "expected KEEL_CLEANUP_TRAP, got %d", (int)reason);
    (*p->counter)++;
    if (p->order_slot && p->seq) {
        *p->order_slot = ++(*p->seq);
    }
}

static const char block_on_long_trap_message[] =
    "abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz"
    "abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz"
    "abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz";

static keel_trap_decision_t block_on_test_trap_decide(void* ctx, const keel_trap_info_t* info,
                                                      bool holding_shared_lock) {
    (void)info;
    require(!holding_shared_lock, "test trap must not hold shared write lock");
    int* hits = (int*)ctx;
    if (hits) (*hits)++;
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static int64_t trap_for_same_context_rethrow(void* arg) {
    (void)arg;
    keel_trap("same-context rethrow");
    return 0;
}

static int64_t rethrow_saved_trap_in_same_context(void* arg) {
    int* decide_hits = (int*)arg;
    keel_trap_info_t trap = {0};
    bool ok = keel_rt_isolate_call(trap_for_same_context_rethrow, NULL,
                                   block_on_test_trap_decide, decide_hits, NULL, &trap);
    require(!ok, "inner trap must be caught before same-context rethrow");
    require(trap.message == keel_rt_last_trap_message(),
            "inner trap message must alias the saved trap message");
    keel_trap_rethrow(&trap);
    return 0;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int* destroy_count;
    int* destroy_order;
    int* seq;
    int* out_value;
    int target_value;
    bool trap_after_suspend;
    bool spawn_child;
    bool retain_waker_before_trap;
    keel_carrier_waker_t* retained_waker_out;
    int step;
} block_on_trap_frame_t;

static int32_t block_on_trap_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    block_on_trap_frame_t* f = (block_on_trap_frame_t*)h;
    if (f->destroy_count) (*f->destroy_count)++;
    if (f->destroy_order && f->seq) *f->destroy_order = ++(*f->seq);
    keel_task_frame_free(ctx, f, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static int32_t block_on_trap_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    block_on_trap_frame_t* f = (block_on_trap_frame_t*)h;
    if (f->step == 0) {
        f->step = 1;
        if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
    }
    if (f->step == 1 && f->spawn_child) {
        f->step = 2;
        uint32_t cflags = 0;
        block_on_trap_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &cflags);
        require(child != NULL, "child trap frame alloc failed");
        memset(child, 0, sizeof(*child));
        child->destroy_count = f->destroy_count;
        child->destroy_order = f->destroy_order;
        child->seq = f->seq;
        child->trap_after_suspend = f->trap_after_suspend;
        child->retain_waker_before_trap = f->retain_waker_before_trap;
        child->retained_waker_out = f->retained_waker_out;
        keel_coro_frame_link(ctx, &child->hdr, block_on_trap_resume, block_on_trap_destroy,
                             "block_on_trap_child", sizeof(*child), cflags);
        return KEEL_POLL_TAILCALL;
    }
    if (f->trap_after_suspend) {
        if (f->retain_waker_before_trap && f->retained_waker_out) {
            keel_carrier_waker_t w = kova_sl_ctx_waker(ctx);
            require(w.target != NULL, "expected valid sync block_on waker");
            keel_waker_retain(w);
            *f->retained_waker_out = w;
        }
        keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, block_on_long_trap_message);
    }
    if (f->out_value) *f->out_value = f->target_value;
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

typedef struct {
    int inner_defer_ran;
    int outer_defer_ran;
    int inner_defer_order;
    int outer_defer_order;
    int frame_destroyed;
    int seq;
    char trap_message[384];
} block_on_init_trap_state_t;

static void fill_block_on_trap_message(char* message, size_t capacity) {
    require(capacity > 256, "trap message test buffer too small");
    for (size_t i = 0; i + 1 < capacity; ++i) message[i] = (char)('a' + (i % 26));
    message[capacity - 1] = '\0';
}

static keel_coro_frame_hdr_t* trapping_block_on_init_cb(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    block_on_init_trap_state_t* st = (block_on_init_trap_state_t*)raw_arg;

    uint32_t flags = 0;
    block_on_trap_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "init trap frame alloc failed");
    memset(f, 0, sizeof(*f));
    f->destroy_count = &st->frame_destroyed;
    keel_coro_frame_link(ctx, &f->hdr, block_on_trap_resume, block_on_trap_destroy,
                         "init_trap_frame", sizeof(*f), flags);

    keel_cleanup_node_t inner_node;
    trap_defer_probe_t inner_probe = {&st->inner_defer_ran, &st->inner_defer_order, &st->seq};
    keel_cleanup_push(&inner_node, KEEL_CLEANUP_KIND_DEFER, record_trap_defer, &inner_probe);

    fill_block_on_trap_message(st->trap_message, sizeof(st->trap_message));
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, st->trap_message);
    return &f->hdr;
}

static int64_t isolated_block_on_init_trap(void* raw) {
    block_on_init_trap_state_t* st = (block_on_init_trap_state_t*)raw;
    keel_cleanup_node_t outer_node;
    trap_defer_probe_t outer_probe = {&st->outer_defer_ran, &st->outer_defer_order, &st->seq};
    keel_cleanup_push(&outer_node, KEEL_CLEANUP_KIND_DEFER, record_trap_defer, &outer_probe);
    keel_sl_block_on_init(trapping_block_on_init_cb, st, NULL);
    keel_cleanup_pop(&outer_node);
    return 1;
}

static keel_coro_frame_hdr_t* normal_block_on_init_cb(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    uint32_t flags = 0;
    block_on_trap_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    require(f != NULL, "normal init frame alloc failed");
    memset(f, 0, sizeof(*f));
    f->out_value = (int*)out;
    f->target_value = *(int*)raw_arg;
    keel_coro_frame_link(ctx, &f->hdr, block_on_trap_resume, block_on_trap_destroy,
                         "normal_init_frame", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_task_ctx_t* ctx;
    keel_coro_frame_hdr_t* root;
    int outer_defer_ran;
} block_on_frame_trap_call_t;

static int64_t isolated_block_on_frame_trap(void* raw) {
    block_on_frame_trap_call_t* c = (block_on_frame_trap_call_t*)raw;
    keel_cleanup_node_t outer_node;
    trap_defer_probe_t outer_probe = {&c->outer_defer_ran, NULL, NULL};
    keel_cleanup_push(&outer_node, KEEL_CLEANUP_KIND_DEFER, record_trap_defer, &outer_probe);
    keel_sl_block_on_frame(c->ctx, c->root);
    keel_cleanup_pop(&outer_node);
    return 1;
}

static void test_block_on_trap_guard_and_recovery(void) {
    keel_cleanup_node_t* top_before = keel_cleanup_top();
    keel_task_ctx_t* tls_before = keel_sl_current_ctx();
    const keel_task_envelope_64b_t* env_before = keel_obs_task_envelope_current();
    int64_t slab_live_before = keel_sl_global_stats().frame_bytes_live;

    {
        int decide_hits = 0;
        keel_trap_info_t trap = {0};
        bool ok = keel_rt_isolate_call(rethrow_saved_trap_in_same_context, &decide_hits,
                                       block_on_test_trap_decide, &decide_hits, NULL, &trap);
        require(!ok, "same-context rethrow must be caught by outer isolate_call");
        require(decide_hits == 2, "same-context rethrow must consult both trap policies, got %d",
                decide_hits);
        require(trap.message && strcmp(trap.message, "same-context rethrow") == 0,
                "same-context rethrow message was corrupted: '%s'", trap.message ? trap.message : "");
    }

    /* 1. Explicit trap inside keel_sl_block_on_init callback. */
    {
        block_on_init_trap_state_t st = {0};
        int decide_hits = 0;
        int64_t res = 99;
        keel_trap_info_t trap = {0};
        bool ok = keel_rt_isolate_call(isolated_block_on_init_trap, &st,
                                       block_on_test_trap_decide, &decide_hits,
                                       &res, &trap);
        require(!ok, "block_on_init trap must be caught by outer isolate_call");
        require(decide_hits == 1, "outer decide handler must run once, got %d", decide_hits);
        require(trap.kind == KEEL_TRAP_KIND_EXPLICIT_PANIC,
                "unexpected trap kind: %d", (int)trap.kind);
        require(trap.message && strlen(trap.message) == sizeof(st.trap_message) - 1,
                "block_on_init trap message was truncated: length=%zu", trap.message ? strlen(trap.message) : 0);
        require(trap.pc_count > 0 && trap.pcs[0] != 0,
                "block_on_init trap PCs were not preserved");
        require(st.inner_defer_ran == 1 && st.outer_defer_ran == 1,
                "expected both inner and outer defers to run: inner=%d outer=%d",
                st.inner_defer_ran, st.outer_defer_ran);
        require(st.inner_defer_order < st.outer_defer_order,
                "inner defer must unwind before outer defer: %d vs %d",
                st.inner_defer_order, st.outer_defer_order);
        require(st.frame_destroyed == 1,
                "linked frame in trapping init_fn must be destroyed, got %d", st.frame_destroyed);
        require(keel_cleanup_top() == top_before, "cleanup top leaked after block_on_init trap");
        require(keel_sl_current_ctx() == tls_before, "TLS ctx leaked after block_on_init trap");
        require(keel_obs_task_envelope_current() == env_before,
                "task envelope leaked after block_on_init trap");
        require(keel_sl_global_stats().frame_bytes_live == slab_live_before,
                "slab bytes leaked after block_on_init trap: live=%" PRId64 " expected=%" PRId64,
                keel_sl_global_stats().frame_bytes_live, slab_live_before);

        /* Re-run block_on_init cleanly after trap. */
        int expected = 777;
        int out_val = 0;
        require(keel_sl_block_on_init(normal_block_on_init_cb, &expected, &out_val) == 0,
                "follow-up block_on_init failed");
        require(out_val == 777, "follow-up block_on_init expected 777, got %d", out_val);
        require(keel_cleanup_top() == top_before, "cleanup top mismatch after follow-up block_on_init");
        require(keel_sl_current_ctx() == tls_before, "TLS ctx mismatch after follow-up block_on_init");
        require(keel_obs_task_envelope_current() == env_before,
                "envelope mismatch after follow-up block_on_init");
        require(keel_sl_global_stats().frame_bytes_live == slab_live_before,
                "slab bytes mismatch after follow-up block_on_init");
    }

    /* 2. Explicit trap inside a suspended child frame under keel_sl_block_on_frame,
     *    including a retained sync_wait waker released only after trap unwind. */
    {
        keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
        require(ctx != NULL, "ctx create failed");
        keel_sl_sync_wait_t* prev_sw = ctx->sync_wait;
        uint8_t prev_is_sync = ctx->is_sync_block_on;

        int destroy_count = 0;
        int destroy_seq = 0;
        int parent_destroy_order = 0;
        keel_carrier_waker_t retained_waker = {0};

        uint32_t flags = 0;
        block_on_trap_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &flags);
        require(parent != NULL, "parent trap frame alloc failed");
        memset(parent, 0, sizeof(*parent));
        parent->destroy_count = &destroy_count;
        parent->destroy_order = &parent_destroy_order;
        parent->seq = &destroy_seq;
        parent->spawn_child = true;
        parent->trap_after_suspend = true;
        parent->retain_waker_before_trap = true;
        parent->retained_waker_out = &retained_waker;
        keel_coro_frame_link(ctx, &parent->hdr, block_on_trap_resume, block_on_trap_destroy,
                             "block_on_trap_parent", sizeof(*parent), flags);

        block_on_frame_trap_call_t call = {.ctx = ctx, .root = &parent->hdr, .outer_defer_ran = 0};
        int decide_hits = 0;
        keel_trap_info_t trap = {0};
        bool ok = keel_rt_isolate_call(isolated_block_on_frame_trap, &call,
                                       block_on_test_trap_decide, &decide_hits,
                                       NULL, &trap);
        require(!ok, "block_on_frame trap must be caught by outer isolate_call");
        require(decide_hits == 1, "outer decide handler must run once, got %d", decide_hits);
        require(call.outer_defer_ran == 1, "outer defer must run on block_on_frame trap");
        require(trap.kind == KEEL_TRAP_KIND_RUNTIME, "unexpected trap kind: %d", (int)trap.kind);
        require(trap.message && strlen(trap.message) == strlen(block_on_long_trap_message),
                "block_on_frame trap message was truncated: length=%zu expected=%zu",
                trap.message ? strlen(trap.message) : 0, strlen(block_on_long_trap_message));
        require(trap.pc_count > 0 && trap.pcs[0] != 0,
                "block_on_frame trap PCs were not preserved");
        require(destroy_count == 2, "expected both child and parent frames destroyed, got %d",
                destroy_count);
        require(parent_destroy_order == 2, "parent must be destroyed after child, got order %d",
                parent_destroy_order);
        require(keel_cleanup_top() == top_before, "cleanup top leaked after block_on_frame trap");
        require(keel_sl_current_ctx() == tls_before, "TLS ctx leaked after block_on_frame trap");
        require(keel_obs_task_envelope_current() == env_before,
                "task envelope leaked after block_on_frame trap");
        require(ctx->sync_wait == prev_sw, "ctx->sync_wait not restored after trap");
        require(ctx->is_sync_block_on == prev_is_sync, "ctx->is_sync_block_on not restored after trap");
        require(ctx->active_frame == NULL && ctx->frame_head == NULL,
                "active_frame/frame_head not cleared after trap");
        require(ctx->wait_op.waker.target == NULL, "wait_op waker not cleared after trap");
        require(ctx->arena.current == NULL || ctx->arena.current->used == 0,
                "slab frame bytes not reclaimed after trap: used=%zu",
                ctx->arena.current ? ctx->arena.current->used : 0);

        /* sw must stay alive until the last retained waker drops sw->refs to 0. */
        require(retained_waker.target != NULL, "expected retained sync_wait waker");
        keel_waker_wake(retained_waker);
        keel_waker_release(retained_waker);

        /* Re-run block_on_frame cleanly on the same ctx after trap. */
        int out_val = 0;
        int next_destroy_count = 0;
        uint32_t next_flags = 0;
        block_on_trap_frame_t* next = keel_task_frame_alloc(ctx, sizeof(*next), &next_flags);
        require(next != NULL, "follow-up frame alloc failed");
        memset(next, 0, sizeof(*next));
        next->destroy_count = &next_destroy_count;
        next->out_value = &out_val;
        next->target_value = 999;
        keel_coro_frame_link(ctx, &next->hdr, block_on_trap_resume, block_on_trap_destroy,
                             "block_on_followup", sizeof(*next), next_flags);

        keel_sl_block_on_frame(ctx, &next->hdr);
        require(out_val == 999 && next_destroy_count == 1,
                "follow-up block_on_frame failed: out=%d destroyed=%d", out_val, next_destroy_count);
        require(ctx->active_frame == NULL && ctx->frame_head == NULL,
                "follow-up block_on_frame left active frame");
        require(ctx->sync_wait == prev_sw && ctx->is_sync_block_on == prev_is_sync,
                "follow-up block_on_frame left sync_wait state");
        require(keel_cleanup_top() == top_before, "cleanup top mismatch after follow-up block_on_frame");
        require(keel_sl_current_ctx() == tls_before, "TLS ctx mismatch after follow-up block_on_frame");
        require(keel_obs_task_envelope_current() == env_before,
                "envelope mismatch after follow-up block_on_frame");

        /* The oversized message remains owned by ctx until this teardown. */
        keel_task_ctx_free(ctx);
        require(keel_sl_global_stats().frame_bytes_live == slab_live_before,
                "slab bytes leaked after ctx free: live=%" PRId64 " expected=%" PRId64,
                keel_sl_global_stats().frame_bytes_live, slab_live_before);
    }
}
typedef struct {
    keel_attenuation_cap_t observed_cap;
    bool net_egress_allowed;
} cap_probe_init_arg_t;

static keel_coro_frame_hdr_t* cap_probe_block_on_init_cb(keel_task_ctx_t* ctx, void* raw_arg,
                                                         void* out) {
    (void)ctx;
    (void)out;
    cap_probe_init_arg_t* p = (cap_probe_init_arg_t*)raw_arg;
    p->observed_cap = keel_cap_current();
    p->net_egress_allowed = keel_cap_require(KEEL_CAP_NET_EGRESS);
    return NULL;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int* destroy_calls;
    int* resume_calls;
    bool pending_destroy_once;
    bool spawn_trapping_child;
    bool trap_immediately;
    bool push_unpopped_defer;
    int* unpopped_defer_ran;
    keel_cleanup_node_t leaked_node;
    int step;
} block_on_edge_frame_t;

static void record_any_defer(void* raw, keel_cleanup_reason_t reason) {
    (void)reason;
    int* counter = (int*)raw;
    if (counter) (*counter)++;
}

static int32_t block_on_edge_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    block_on_edge_frame_t* f = (block_on_edge_frame_t*)h;
    if (f->destroy_calls) (*f->destroy_calls)++;
    if (f->pending_destroy_once) {
        f->pending_destroy_once = false;
        ctx->park_kind = KEEL_SL_PARK_YIELD;
        return KEEL_POLL_PENDING;
    }
    keel_task_frame_free(ctx, f, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static int32_t block_on_edge_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    block_on_edge_frame_t* f = (block_on_edge_frame_t*)h;
    if (f->resume_calls) (*f->resume_calls)++;
    if (f->push_unpopped_defer) {
        f->push_unpopped_defer = false;
        keel_cleanup_push(&f->leaked_node, KEEL_CLEANUP_KIND_DEFER, record_any_defer,
                          f->unpopped_defer_ran);
        return KEEL_POLL_READY;
    }
    if (f->spawn_trapping_child && f->step == 0) {
        f->step = 1;
        uint32_t cflags = 0;
        block_on_edge_frame_t* child = keel_task_frame_alloc(ctx, sizeof(*child), &cflags);
        require(child != NULL, "async destroy child alloc failed");
        memset(child, 0, sizeof(*child));
        child->destroy_calls = f->destroy_calls;
        child->trap_immediately = true;
        keel_coro_frame_link(ctx, &child->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "edge_trapping_child", sizeof(*child), cflags);
        return KEEL_POLL_TAILCALL;
    }
    if (f->trap_immediately) {
        keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "edge child trap");
    }
    return KEEL_POLL_READY;
}

#if !defined(_WIN32)
typedef struct {
    int inner_defer_ran;
    int outer_lock_poison_ran;
    int outer_defer_ran;
    int inner_order;
    int lock_poison_order;
    int outer_defer_order;
    int seq;
    int swallowed;
} shared_trap_probe_t;

static void record_shared_cleanup(void* raw, keel_cleanup_reason_t reason) {
    trap_defer_probe_t* p = (trap_defer_probe_t*)raw;
    if (reason != KEEL_CLEANUP_TRAP) return;
    (*p->counter)++;
    if (p->order_slot && p->seq) {
        *p->order_slot = ++(*p->seq);
    }
}

static int64_t abort_err_mgr_handler(void* ctx, const char* kind, const char* msg,
                                     int64_t holding_shared_lock) {
    (void)ctx;
    (void)kind;
    (void)msg;
    (void)holding_shared_lock;
    return KEEL_TRAP_POISON_AND_ABORT;
}

static keel_trap_decision_t always_isolate_decide(void* ctx, const keel_trap_info_t* info,
                                                  bool holding_shared_lock) {
    (void)ctx;
    (void)info;
    (void)holding_shared_lock;
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static int64_t nested_trapping_entry(void* raw) {
    (void)raw;
    keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "nested unrecoverable trap");
    return 0;
}

static keel_coro_frame_hdr_t* passthrough_trapping_init_cb(keel_task_ctx_t* ctx, void* raw_arg,
                                                           void* out) {
    (void)ctx;
    (void)out;
    shared_trap_probe_t* sh = (shared_trap_probe_t*)raw_arg;
    keel_cleanup_node_t inner_node;
    trap_defer_probe_t inner_probe = {&sh->inner_defer_ran, &sh->inner_order, &sh->seq};
    keel_cleanup_push(&inner_node, KEEL_CLEANUP_KIND_DEFER, record_shared_cleanup, &inner_probe);
    keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, "unrecoverable passthrough trap");
    return NULL;
}

static keel_coro_frame_hdr_t* nested_isolate_init_cb(keel_task_ctx_t* ctx, void* raw_arg,
                                                     void* out) {
    (void)ctx;
    (void)out;
    shared_trap_probe_t* sh = (shared_trap_probe_t*)raw_arg;
    bool ok = keel_rt_isolate_call(nested_trapping_entry, NULL, always_isolate_decide, NULL, NULL,
                                   NULL);
    (void)ok;
    sh->swallowed = 1;
    return NULL;
}

static shared_trap_probe_t* alloc_shared_probe(FILE** out_tmp) {
    FILE* tmp = tmpfile();
    require(tmp != NULL, "tmpfile failed");
    require(ftruncate(fileno(tmp), (off_t)sizeof(shared_trap_probe_t)) == 0, "ftruncate failed");
    void* mem = mmap(NULL, sizeof(shared_trap_probe_t), PROT_READ | PROT_WRITE, MAP_SHARED,
                     fileno(tmp), 0);
    require(mem != MAP_FAILED, "mmap shared probe failed");
    memset(mem, 0, sizeof(shared_trap_probe_t));
    *out_tmp = tmp;
    return (shared_trap_probe_t*)mem;
}

static void free_shared_probe(shared_trap_probe_t* sh, FILE* tmp) {
    require(munmap(sh, sizeof(shared_trap_probe_t)) == 0, "munmap shared probe failed");
    fclose(tmp);
}
#endif

static void test_block_on_isolation_and_reentry_contracts(void) {
    keel_cleanup_node_t* top_before = keel_cleanup_top();
    keel_task_ctx_t* tls_before = keel_sl_current_ctx();
    int64_t slab_live_before = keel_sl_global_stats().frame_bytes_live;

    /* 3. P0-1: Outer CapScope attenuation must remain active inside block_on_init. */
    {
        keel_cap_scope_t cap_scope;
        memset(&cap_scope, 0, sizeof(cap_scope));
        keel_cap_scope_push(&cap_scope, (keel_attenuation_cap_t){KEEL_CAP_FS_READ});
        cap_probe_init_arg_t probe = {0};
        require(keel_sl_block_on_init(cap_probe_block_on_init_cb, &probe, NULL) == 0,
                "cap probe block_on_init failed");
        require(probe.observed_cap.mask == KEEL_CAP_FS_READ,
                "block_on_init lost outer CapScope attenuation: got=0x%" PRIx64,
                probe.observed_cap.mask);
        require(!probe.net_egress_allowed, "block_on_init bypassed net egress attenuation");
        keel_cap_scope_pop(&cap_scope);
        require(keel_cleanup_top() == top_before, "cleanup top leaked after cap probe");
    }

#if !defined(_WIN32)
    /* 4. P0-1: Unrecoverable POISON_AND_ABORT trap inside local_ctx must unwind
     *    through outer KEEL_CLEANUP_KIND_LOCK_POISON and outer defer. */
    {
        FILE* tmp = NULL;
        shared_trap_probe_t* sh = alloc_shared_probe(&tmp);
        pid_t pid = fork();
        require(pid >= 0, "fork failed for passthrough trap test");
        if (pid == 0) {
            keel_cleanup_node_t outer_defer;
            trap_defer_probe_t defer_probe = {&sh->outer_defer_ran, &sh->outer_defer_order,
                                              &sh->seq};
            keel_cleanup_push(&outer_defer, KEEL_CLEANUP_KIND_DEFER, record_shared_cleanup,
                              &defer_probe);

            keel_cleanup_node_t lock_poison;
            trap_defer_probe_t poison_probe = {&sh->outer_lock_poison_ran, &sh->lock_poison_order,
                                               &sh->seq};
            keel_cleanup_push(&lock_poison, KEEL_CLEANUP_KIND_LOCK_POISON, record_shared_cleanup,
                              &poison_probe);

            keel_err_mgr_push(abort_err_mgr_handler, NULL);
            keel_sl_block_on_init(passthrough_trapping_init_cb, sh, NULL);
            _Exit(0);
        }
        int status = 0;
        require(waitpid(pid, &status, 0) == pid, "waitpid failed");
        require(WIFEXITED(status) && WEXITSTATUS(status) == 101,
                "expected exit 101 on passthrough trap, status=0x%x", status);
        require(sh->inner_defer_ran == 1, "inner defer must run on unrecoverable trap");
        require(sh->outer_lock_poison_ran == 1,
                "outer LOCK_POISON must run when unrecoverable trap unwinds local_ctx");
        require(sh->outer_defer_ran == 1,
                "outer defer must run when unrecoverable trap unwinds local_ctx");
        require(sh->inner_order < sh->lock_poison_order &&
                    sh->lock_poison_order < sh->outer_defer_order,
                "expected LIFO unwind order inner(%d) < lock_poison(%d) < outer_defer(%d)",
                sh->inner_order, sh->lock_poison_order, sh->outer_defer_order);
        free_shared_probe(sh, tmp);
    }

    /* 5. P0-2a: Outer shared_write_lock_depth > 0 prevents nested isolate_call
     *    inside block_on_init from swallowing a trap. */
    {
        FILE* tmp = NULL;
        shared_trap_probe_t* sh = alloc_shared_probe(&tmp);
        pid_t pid = fork();
        require(pid >= 0, "fork failed for shared write lock test");
        if (pid == 0) {
            keel_cleanup_node_t lock_poison;
            trap_defer_probe_t poison_probe = {&sh->outer_lock_poison_ran, &sh->lock_poison_order,
                                               &sh->seq};
            keel_cleanup_push(&lock_poison, KEEL_CLEANUP_KIND_LOCK_POISON, record_shared_cleanup,
                              &poison_probe);
            keel_rt_enter_shared_write_lock();
            keel_sl_block_on_init(nested_isolate_init_cb, sh, NULL);
            keel_rt_exit_shared_write_lock();
            _Exit(0);
        }
        int status = 0;
        require(waitpid(pid, &status, 0) == pid, "waitpid failed");
        require(WIFEXITED(status) && WEXITSTATUS(status) == 101,
                "expected exit 101 under shared write lock, status=0x%x", status);
        require(sh->swallowed == 0, "nested isolate_call must not swallow trap under write lock");
        require(sh->outer_lock_poison_ran == 1, "outer LOCK_POISON must run under write lock");
        free_shared_probe(sh, tmp);
    }

    /* 6. P0-2b: Outer ErrorManager returning POISON_AND_ABORT prevents nested
     *    isolate_call inside block_on_init from swallowing a trap. */
    {
        FILE* tmp = NULL;
        shared_trap_probe_t* sh = alloc_shared_probe(&tmp);
        pid_t pid = fork();
        require(pid >= 0, "fork failed for outer ErrorManager test");
        if (pid == 0) {
            keel_cleanup_node_t lock_poison;
            trap_defer_probe_t poison_probe = {&sh->outer_lock_poison_ran, &sh->lock_poison_order,
                                               &sh->seq};
            keel_cleanup_push(&lock_poison, KEEL_CLEANUP_KIND_LOCK_POISON, record_shared_cleanup,
                              &poison_probe);
            keel_err_mgr_push(abort_err_mgr_handler, NULL);
            keel_sl_block_on_init(nested_isolate_init_cb, sh, NULL);
            _Exit(0);
        }
        int status = 0;
        require(waitpid(pid, &status, 0) == pid, "waitpid failed");
        require(WIFEXITED(status) && WEXITSTATUS(status) == 101,
                "expected exit 101 under POISON_AND_ABORT ErrorManager, status=0x%x", status);
        require(sh->swallowed == 0,
                "nested isolate_call must not swallow trap under outer POISON_AND_ABORT");
        require(sh->outer_lock_poison_ran == 1,
                "outer LOCK_POISON must run under outer POISON_AND_ABORT");
        free_shared_probe(sh, tmp);
    }
#endif

    /* 7. P1-1: Parent destroy_fn returning KEEL_POLL_PENDING once during child trap
     *    must drain both frames completely with zero slab/heap leak. */
    for (int use_heap = 0; use_heap < 2; ++use_heap) {
        keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
        require(ctx != NULL, "ctx create failed");

        int destroy_calls = 0;
        int parent_resumes = 0;
        uint32_t pflags = use_heap ? KEEL_CORO_HDR_HEAP_FALLBACK : 0u;
        block_on_edge_frame_t* parent = keel_task_frame_alloc(ctx, sizeof(*parent), &pflags);
        require(parent != NULL, "parent alloc failed");
        memset(parent, 0, sizeof(*parent));
        parent->destroy_calls = &destroy_calls;
        parent->resume_calls = &parent_resumes;
        parent->pending_destroy_once = true;
        parent->spawn_trapping_child = true;
        keel_coro_frame_link(ctx, &parent->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "edge_pending_destroy_parent", sizeof(*parent), pflags);

        block_on_frame_trap_call_t call = {.ctx = ctx, .root = &parent->hdr, .outer_defer_ran = 0};
        int decide_hits = 0;
        keel_trap_info_t trap = {0};
        bool ok = keel_rt_isolate_call(isolated_block_on_frame_trap, &call,
                                       block_on_test_trap_decide, &decide_hits, NULL, &trap);
        require(!ok, "async-destroy trap must be caught by outer isolate_call");
        require(decide_hits == 1, "expected 1 decide hit, got %d", decide_hits);
        require(parent_resumes == 1, "parent resume_fn must not re-run during cancel drain: %d",
                parent_resumes);
        require(destroy_calls == 3,
                "expected child(1) + parent(2: PENDING then READY) destroy calls, got %d",
                destroy_calls);
        require(ctx->active_frame == NULL && ctx->frame_head == NULL,
                "active_frame/frame_head not cleared after async destroy drain");
        require(ctx->arena.current == NULL || ctx->arena.current->used == 0,
                "slab bytes leaked after async destroy drain");
        keel_task_ctx_free(ctx);
        require(keel_sl_global_stats().frame_bytes_live == slab_live_before,
                "global slab bytes leaked after async destroy drain");
    }

    /* 8. P1-2: Same-ctx re-entry (keel_sl_current_ctx() == ctx) with unpopped inner
     *    cleanup node and nested keel_sl_block_on_frame preserving outer active_frame. */
    {
        keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
        require(ctx != NULL, "ctx create failed");
        keel_task_ctx_t* saved_tls = keel_sl_swap_ctx(ctx);
        keel_cleanup_node_t* ctx_top_before = keel_cleanup_top();

        /* 8a: Same-ctx frame leaves an unpopped defer node; must unwind cleanly without
         *     triggering "cleanup pop out of order". */
        int leaked_defer_ran = 0;
        int inner_destroy_calls = 0;
        uint32_t lflags = 0;
        block_on_edge_frame_t* leak_f = keel_task_frame_alloc(ctx, sizeof(*leak_f), &lflags);
        require(leak_f != NULL, "leak frame alloc failed");
        memset(leak_f, 0, sizeof(*leak_f));
        leak_f->destroy_calls = &inner_destroy_calls;
        leak_f->push_unpopped_defer = true;
        leak_f->unpopped_defer_ran = &leaked_defer_ran;
        keel_coro_frame_link(ctx, &leak_f->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "same_ctx_leaked_defer", sizeof(*leak_f), lflags);
        keel_sl_block_on_frame(ctx, &leak_f->hdr);
        require(leaked_defer_ran == 1, "unpopped same-ctx defer must unwind on exit, got %d",
                leaked_defer_ran);
        require(inner_destroy_calls == 1, "same-ctx frame must destroy once, got %d",
                inner_destroy_calls);
        require(keel_cleanup_top() == ctx_top_before, "same-ctx cleanup top mismatch");
        require(keel_sl_current_ctx() == ctx, "same-ctx TLS mismatch");

        /* 8b: Nested block_on_frame on same ctx with an outer active frame already linked:
         *     both normal completion and trapping inner frame must preserve outer active_frame. */
        int outer_resumes = 0;
        int outer_destroys = 0;
        uint32_t oflags = 0;
        block_on_edge_frame_t* outer = keel_task_frame_alloc(ctx, sizeof(*outer), &oflags);
        require(outer != NULL, "outer frame alloc failed");
        memset(outer, 0, sizeof(*outer));
        outer->resume_calls = &outer_resumes;
        outer->destroy_calls = &outer_destroys;
        keel_coro_frame_link(ctx, &outer->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "same_ctx_outer", sizeof(*outer), oflags);

        /* Nested normal inner frame */
        int nested_ok_destroys = 0;
        uint32_t n1flags = 0;
        block_on_edge_frame_t* nested_ok = keel_task_frame_alloc(ctx, sizeof(*nested_ok), &n1flags);
        require(nested_ok != NULL, "nested ok frame alloc failed");
        memset(nested_ok, 0, sizeof(*nested_ok));
        nested_ok->destroy_calls = &nested_ok_destroys;
        keel_coro_frame_link(ctx, &nested_ok->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "same_ctx_nested_ok", sizeof(*nested_ok), n1flags);
        keel_sl_block_on_frame(ctx, &nested_ok->hdr);
        require(nested_ok_destroys == 1, "nested ok frame must destroy once");
        require(outer_resumes == 0 && outer_destroys == 0,
                "nested normal block_on_frame must not touch outer frame");
        require(ctx->active_frame == &outer->hdr && ctx->frame_head == &outer->hdr.async_hdr,
                "outer active_frame not restored after nested normal block_on_frame");

        /* Nested trapping inner frame */
        int nested_trap_destroys = 0;
        uint32_t n2flags = 0;
        block_on_edge_frame_t* nested_trap =
            keel_task_frame_alloc(ctx, sizeof(*nested_trap), &n2flags);
        require(nested_trap != NULL, "nested trap frame alloc failed");
        memset(nested_trap, 0, sizeof(*nested_trap));
        nested_trap->destroy_calls = &nested_trap_destroys;
        nested_trap->trap_immediately = true;
        keel_coro_frame_link(ctx, &nested_trap->hdr, block_on_edge_resume, block_on_edge_destroy,
                             "same_ctx_nested_trap", sizeof(*nested_trap), n2flags);
        block_on_frame_trap_call_t nested_call = {
            .ctx = ctx, .root = &nested_trap->hdr, .outer_defer_ran = 0};
        int decide_hits = 0;
        keel_trap_info_t trap = {0};
        bool ok = keel_rt_isolate_call(isolated_block_on_frame_trap, &nested_call,
                                       block_on_test_trap_decide, &decide_hits, NULL, &trap);
        require(!ok && decide_hits == 1, "nested same-ctx trap must be caught once");
        require(nested_call.outer_defer_ran == 1, "nested same-ctx outer defer must run");
        require(nested_trap_destroys == 1, "nested trapping frame must be destroyed");
        require(outer_resumes == 0 && outer_destroys == 0,
                "nested trapping block_on_frame must not touch outer frame");
        require(ctx->active_frame == &outer->hdr && ctx->frame_head == &outer->hdr.async_hdr,
                "outer active_frame not restored after nested trapping block_on_frame");
        require(keel_cleanup_top() == ctx_top_before,
                "same-ctx cleanup top leaked after nested trap");

        /* Finish outer frame cleanly */
        keel_sl_block_on_frame(ctx, &outer->hdr);
        require(outer_resumes == 1 && outer_destroys == 1,
                "outer frame must run and destroy cleanly: r=%d d=%d", outer_resumes,
                outer_destroys);
        require(ctx->active_frame == NULL && ctx->frame_head == NULL,
                "outer frame left active after completion");

        keel_sl_swap_ctx(saved_tls);
        keel_task_ctx_free(ctx);
        require(keel_cleanup_top() == top_before, "cleanup top mismatch after same-ctx tests");
        require(keel_sl_current_ctx() == tls_before, "TLS ctx mismatch after same-ctx tests");
        require(keel_sl_global_stats().frame_bytes_live == slab_live_before,
                "slab bytes leaked after same-ctx tests");
    }
}

static int count_open_fds(void) {
#if defined(__linux__)
    const char* fd_dir = "/proc/self/fd";
#elif defined(__APPLE__)
    const char* fd_dir = "/dev/fd";
#else
    return -1;
#endif
#if defined(__linux__) || defined(__APPLE__)
    DIR* dir = opendir(fd_dir);
    if (!dir) return -1;
    int count = 0;
    struct dirent* ent;
    while ((ent = readdir(dir)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        count++;
    }
    closedir(dir);
    return count;
#endif
}

static bool wait_sync_notified(keel_task_ctx_t* ctx, uint64_t timeout_ns) {
    keel_sl_sync_wait_t* sw = ctx->sync_wait;
    uint64_t deadline = keel_monotonic_now_ns() + timeout_ns;
    keel_os_mutex_lock(&sw->gate);
    while (!sw->notified) {
        if (keel_monotonic_now_ns() >= deadline) break;
        (void)keel_os_cond_wait(&sw->cond, &sw->gate, deadline);
    }
    bool got = sw->notified;
    keel_os_mutex_unlock(&sw->gate);
    return got;
}

static int64_t try_accept_bounded(int64_t listener, uint64_t timeout_ns) {
    uint64_t deadline = keel_monotonic_now_ns() + timeout_ns;
    for (;;) {
        int64_t peer = kova_tcp_step_accept(listener);
        if (peer >= 0) return peer;
        if (peer != -2 && peer != -3) return -1;
        if (keel_monotonic_now_ns() >= deadline) return -1;
        keel_wait_spin_yield();
    }
}

static void require_peer_observes_close(int64_t peer, uint64_t timeout_ns, const char* label) {
    uint64_t deadline = keel_monotonic_now_ns() + timeout_ns;
    char probe = 0;
    for (;;) {
        int64_t n = kova_tcp_step_recv(peer, &probe, 1, false);
        if (n == 0 || n == -1) return; /* EOF or RST: client socket was closed */
        require(n == -2 || n == -3, "%s: unexpected peer recv result %" PRId64, label, n);
        require(keel_monotonic_now_ns() < deadline,
                "%s: timed out waiting for peer to observe client socket close (FD leak)", label);
        keel_wait_spin_yield();
    }
}

static void drain_listener_peers(int64_t listener, bool verify_closed) {
    for (;;) {
        int64_t peer = kova_tcp_step_accept(listener);
        if (peer < 0) break;
        if (verify_closed) {
            require_peer_observes_close(peer, 500u * 1000u * 1000u, "drain_listener_peers");
        }
        keel_tcp_close(peer);
    }
}

typedef struct {
    int64_t port;
    int64_t* out_fd;
} connect_loopback_test_arg_t;

static keel_coro_frame_hdr_t* connect_loopback_test_init(keel_task_ctx_t* ctx, void* raw_arg, void* out) {
    (void)out;
    connect_loopback_test_arg_t* a = (connect_loopback_test_arg_t*)raw_arg;
    return keel_sl_tcp_connect_loopback_init(ctx, a->port, a->out_fd);
}

static void test_tcp_connect_loopback_ownership_and_cancel(void) {
    const uint64_t kTimeoutNs = 500u * 1000u * 1000u;
    int64_t listener = keel_tcp_listen_loopback(0);
    require(listener >= 0, "tcp_listen_loopback failed");
    int64_t port = keel_tcp_local_port(listener);
    require(port > 0, "tcp_local_port failed");

    /* 1. Normal connect completes: delivered FD survives frame destroy and communicates. */
    {
        int64_t conn_fd = -1;
        connect_loopback_test_arg_t arg = {.port = port, .out_fd = &conn_fd};
        keel_sl_block_on_init(connect_loopback_test_init, &arg, NULL);
        require(conn_fd >= 0, "normal stackless loopback connect failed");
        int64_t peer = keel_tcp_accept(listener);
        require(peer >= 0, "accept for normal loopback connect failed");

        const char* ping = "PING-LB";
        char buf[16] = {0};
        require(keel_tcp_send_bytes(conn_fd, ping, 7) == 7, "client send failed");
        require(keel_tcp_recv_bytes(peer, buf, 7, 0) == 7 && memcmp(buf, ping, 7) == 0,
                "server recv mismatch: '%s'", buf);

        const char* pong = "PONG-LB";
        memset(buf, 0, sizeof(buf));
        require(keel_tcp_send_bytes(peer, pong, 7) == 7, "server send failed");
        require(keel_tcp_recv_bytes(conn_fd, buf, 7, 0) == 7 && memcmp(buf, pong, 7) == 0,
                "client recv mismatch: '%s'", buf);

        keel_tcp_close(peer);
        keel_tcp_close(conn_fd);
    }

    /* Reactor is now warmed up; capture stable process FD baseline when supported. */
    int baseline_fds = count_open_fds();

    /* 2. Pending frame -> immediate keel_sl_trampoline_cancel (+ re-entrant cancel hook). */
    bool direct_cancel_hook_used = false;
    for (int i = 0; i < 8; ++i) {
        keel_task_ctx_t* ctx = create_wait_ctx();
        keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
        int64_t out_fd = -99;
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_connect_loopback_init(ctx, port, &out_fd);
        if (frame) {
            if (!direct_cancel_hook_used && ctx->park_cancel_fn) {
                void (*cancel_fn)(void*) = ctx->park_cancel_fn;
                void* cancel_arg = ctx->park_cancel_arg;
                cancel_fn(cancel_arg);
                cancel_fn(cancel_arg); /* must be idempotent */
                direct_cancel_hook_used = true;
            }
            require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY,
                    "direct loopback cancel must complete immediately");
            require(out_fd == -99, "canceled pending loopback connect must not deliver fd");
            int64_t peer = try_accept_bounded(listener, 20u * 1000u * 1000u);
            if (peer >= 0) {
                require_peer_observes_close(peer, kTimeoutNs, "direct pending cancel");
                keel_tcp_close(peer);
            }
        } else if (out_fd >= 0) {
            keel_tcp_close(out_fd);
            int64_t peer = try_accept_bounded(listener, kTimeoutNs);
            if (peer >= 0) keel_tcp_close(peer);
        }
        keel_sl_swap_ctx(prev);
        free_wait_ctx(ctx);
    }
    /* Immediate connect success is valid, so the pending branch is optional. */
    drain_listener_peers(listener, true);
    if (baseline_fds >= 0) {
        int after = count_open_fds();
        require(after == baseline_fds, "FD leak after direct cancel: baseline=%d after=%d",
                baseline_fds, after);
    }

    /* 3. Reactor already notified, frame not yet resumed -> keel_sl_trampoline_cancel. */
    for (int i = 0; i < 6; ++i) {
        keel_task_ctx_t* ctx = create_wait_ctx();
        keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
        int64_t out_fd = -99;
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_connect_loopback_init(ctx, port, &out_fd);
        if (frame) {
            require(wait_sync_notified(ctx, kTimeoutNs),
                    "reactor did not notify pending loopback connect before cancel");
            require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY,
                    "notified-before-resume cancel must complete");
            require(out_fd == -99, "notified-before-resume cancel must not deliver fd");
            int64_t peer = try_accept_bounded(listener, kTimeoutNs);
            require(peer >= 0, "expected accepted peer for notified loopback connect");
            require_peer_observes_close(peer, kTimeoutNs, "notified-before-resume cancel");
            keel_tcp_close(peer);
        } else if (out_fd >= 0) {
            keel_tcp_close(out_fd);
            int64_t peer = try_accept_bounded(listener, kTimeoutNs);
            if (peer >= 0) keel_tcp_close(peer);
        }
        keel_sl_swap_ctx(prev);
        free_wait_ctx(ctx);
    }
    /* Immediate connect success is valid, so the pending branch is optional. */
    drain_listener_peers(listener, true);
    if (baseline_fds >= 0) {
        int after = count_open_fds();
        require(after == baseline_fds, "FD leak after notified-before-resume cancel: baseline=%d after=%d",
                baseline_fds, after);
    }

    /* 4a. Connection failure (ECONNREFUSED) closes socket once without double-close. */
    {
        int64_t dead_listener = keel_tcp_listen_loopback(0);
        require(dead_listener >= 0, "dead listener create failed");
        int64_t dead_port = keel_tcp_local_port(dead_listener);
        require(dead_port > 0, "dead listener port failed");
        keel_tcp_close(dead_listener);

        for (int i = 0; i < 4; ++i) {
            int64_t out_fd = -99;
            connect_loopback_test_arg_t arg = {.port = dead_port, .out_fd = &out_fd};
            keel_sl_block_on_init(connect_loopback_test_init, &arg, NULL);
            require(out_fd == -1, "connect to closed port must fail with -1, got %" PRId64, out_fd);
        }
        require(keel_tcp_local_port(listener) == port, "sentinel listener FD corrupted after connect failure");
        if (baseline_fds >= 0) {
            int after = count_open_fds();
            require(after == baseline_fds, "FD mismatch after connect failure: baseline=%d after=%d",
                    baseline_fds, after);
        }
    }

    /* 4b. Cancel-notification path (pre-canceled and in-flight cancel) closes once without double-close. */
    for (int i = 0; i < 4; ++i) {
        keel_task_ctx_t* ctx = create_wait_ctx();
        keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
        if ((i & 1) == 0) {
            keel_cancel_trigger(&ctx->task_cancel);
        }
        int64_t out_fd = -99;
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_connect_loopback_init(ctx, port, &out_fd);
        if (frame) {
            keel_cancel_trigger(&ctx->task_cancel);
            require(wait_sync_notified(ctx, kTimeoutNs),
                    "reactor did not notify canceled loopback connect");
            require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
                    "resuming canceled loopback connect must complete");
        }
        if (out_fd >= 0) {
            keel_tcp_close(out_fd);
        } else {
            require(out_fd == -1, "canceled loopback connect expected -1, got %" PRId64, out_fd);
        }
        keel_sl_swap_ctx(prev);
        free_wait_ctx(ctx);
    }
    drain_listener_peers(listener, true);
    require(keel_tcp_local_port(listener) == port, "sentinel listener FD corrupted after cancel notification");
    if (baseline_fds >= 0) {
        int after = count_open_fds();
        require(after == baseline_fds, "FD mismatch after cancel notification: baseline=%d after=%d",
                baseline_fds, after);
    }

    /* 5. out == NULL reclaims undelivered FD on both immediate and async completion. */
    for (int i = 0; i < 8; ++i) {
        keel_task_ctx_t* ctx = create_wait_ctx();
        keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_connect_loopback_init(ctx, port, NULL);
        if (frame) {
            require(wait_sync_notified(ctx, kTimeoutNs),
                    "reactor did not notify out==NULL loopback connect");
            require(keel_sl_trampoline_run(ctx) == KEEL_POLL_READY,
                    "out==NULL loopback connect resume must complete");
        }
        int64_t peer = try_accept_bounded(listener, kTimeoutNs);
        require(peer >= 0, "expected accepted peer for out==NULL loopback connect");
        require_peer_observes_close(peer, kTimeoutNs, "out==NULL undelivered fd");
        keel_tcp_close(peer);
        keel_sl_swap_ctx(prev);
        free_wait_ctx(ctx);
    }
    /* Immediate connect success is valid, so the pending branch is optional. */
    if (baseline_fds >= 0) {
        int after = count_open_fds();
        require(after == baseline_fds, "FD leak after out==NULL connect: baseline=%d after=%d",
                baseline_fds, after);
    }

    /* 6. Borrowed sockets (e.g. SL_IO_TCP_ACCEPT) must NOT be closed on cancel. */
    {
        keel_task_ctx_t* ctx = create_wait_ctx();
        keel_task_ctx_t* prev = keel_sl_swap_ctx(ctx);
        int64_t acc_fd = -99;
        keel_coro_frame_hdr_t* frame = keel_sl_tcp_accept_init(ctx, listener, &acc_fd);
        require(frame != NULL, "idle listener accept must return pending frame");
        require(keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING, "idle listener accept must park");
        require(keel_sl_trampoline_cancel(ctx) == KEEL_POLL_READY, "accept cancel must complete");
        keel_sl_swap_ctx(prev);
        free_wait_ctx(ctx);

        /* Verify listener is still open and accepts a new connection. */
        int64_t conn_fd = -1;
        connect_loopback_test_arg_t arg = {.port = port, .out_fd = &conn_fd};
        keel_sl_block_on_init(connect_loopback_test_init, &arg, NULL);
        require(conn_fd >= 0, "listener must remain usable after canceled accept");
        int64_t peer = keel_tcp_accept(listener);
        require(peer >= 0, "listener accept must still succeed after canceled accept");
        keel_tcp_close(peer);
        keel_tcp_close(conn_fd);
    }
    if (baseline_fds >= 0) {
        int after = count_open_fds();
        require(after == baseline_fds, "FD mismatch after borrowed-socket cancel: baseline=%d after=%d",
                baseline_fds, after);
    }

    keel_tcp_close(listener);
}

int main(void) {
    test_abi_layout_and_arena();
    test_lldb_fp_chain_and_cancel();
    test_o1_trampoline_10000_deep();
    test_task_ctx_migration_4_workers();
    test_comutex_and_semaphore();
    test_once_and_singleflight();
    test_mpmc_and_select12();
    test_tcp_http_reactor_stackless();
    test_offload_and_vscope_stackless();
    test_offload_async_notify_and_cancel_lifecycle();
    test_offload_async_precancel_and_concurrent_lifecycle();
    test_tcp_connect_addr_detached_and_cancel_ownership();
    test_tcp_connect_loopback_ownership_and_cancel();
    test_waitop_and_select_destroy_under_foreign_tls();
    test_singleflight_promoted_leader_cancel_and_reuse();
    test_trampoline_run_cancelling_destroy_no_uaf();
    test_vscope_record_error_null_and_zero_scope();
    test_block_on_trap_guard_and_recovery();
    test_block_on_isolation_and_reentry_contracts();
    puts("m23 task arena & stackless runtime tests passed");
    return 0;
}
