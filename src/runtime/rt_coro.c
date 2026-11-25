#define _GNU_SOURCE
#include "keel/runtime/rt_coro.h"

#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <windows.h>
#else
#include <sys/mman.h>
#include <unistd.h>
#endif

#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

static KEEL_THREAD_LOCAL keel_coro_ctx_t g_sched_ctx;
static KEEL_THREAD_LOCAL keel_coro_t* g_current_coro = NULL;

#if defined(_WIN32)
static void CALLBACK keel_coro_fiber_trampoline(void* param) {
    keel_coro_t* c = (keel_coro_t*)param;
    if (c && c->fn) {
        c->fn(c->arg);
    }
    if (c) {
        c->finished = true;
    }
    SwitchToFiber(g_sched_ctx.fiber);
}
#elif defined(__x86_64__)
__attribute__((noinline, naked))
static void keel_ctx_switch(keel_coro_ctx_t* from, keel_coro_ctx_t* to) {
    __asm__ volatile(
        "movq %rsp, 0(%rdi)\n\t"
        "movq %rbx, 8(%rdi)\n\t"
        "movq %rbp, 16(%rdi)\n\t"
        "movq %r12, 24(%rdi)\n\t"
        "movq %r13, 32(%rdi)\n\t"
        "movq %r14, 40(%rdi)\n\t"
        "movq %r15, 48(%rdi)\n\t"
        "movq 0(%rsi), %rsp\n\t"
        "movq 8(%rsi), %rbx\n\t"
        "movq 16(%rsi), %rbp\n\t"
        "movq 24(%rsi), %r12\n\t"
        "movq 32(%rsi), %r13\n\t"
        "movq 40(%rsi), %r14\n\t"
        "movq 48(%rsi), %r15\n\t"
        "ret\n\t");
}

static void keel_coro_trampoline(void) {
    keel_coro_t* c = g_current_coro;
    if (c && c->fn) {
        c->fn(c->arg);
    }
    if (c) {
        c->finished = true;
        keel_ctx_switch(&c->ctx, &g_sched_ctx);
    }
    __builtin_unreachable();
}
#elif defined(__aarch64__) || defined(__arm64__)
__attribute__((noinline, naked))
static void keel_ctx_switch(keel_coro_ctx_t* from, keel_coro_ctx_t* to) {
    __asm__ volatile(
        "stp x19, x20, [x0, #0]\n\t"
        "stp x21, x22, [x0, #16]\n\t"
        "stp x23, x24, [x0, #32]\n\t"
        "stp x25, x26, [x0, #48]\n\t"
        "stp x27, x28, [x0, #64]\n\t"
        "stp x29, x30, [x0, #80]\n\t"
        "mov x9, sp\n\t"
        "str x9, [x0, #96]\n\t"
        "stp d8, d9, [x0, #104]\n\t"
        "stp d10, d11, [x0, #120]\n\t"
        "stp d12, d13, [x0, #136]\n\t"
        "stp d14, d15, [x0, #152]\n\t"
        "ldp x19, x20, [x1, #0]\n\t"
        "ldp x21, x22, [x1, #16]\n\t"
        "ldp x23, x24, [x1, #32]\n\t"
        "ldp x25, x26, [x1, #48]\n\t"
        "ldp x27, x28, [x1, #64]\n\t"
        "ldp x29, x30, [x1, #80]\n\t"
        "ldr x9, [x1, #96]\n\t"
        "mov sp, x9\n\t"
        "ldp d8, d9, [x1, #104]\n\t"
        "ldp d10, d11, [x1, #120]\n\t"
        "ldp d12, d13, [x1, #136]\n\t"
        "ldp d14, d15, [x1, #152]\n\t"
        "ret\n\t");
}

static void keel_coro_trampoline(void) {
    keel_coro_t* c = g_current_coro;
    if (c && c->fn) {
        c->fn(c->arg);
    }
    if (c) {
        c->finished = true;
        keel_ctx_switch(&c->ctx, &g_sched_ctx);
    }
    __builtin_unreachable();
}
#endif

static size_t coro_guard_size(void) {
#if defined(_WIN32)
    return KEEL_CORO_GUARD_SIZE;
#else
    long ps = sysconf(_SC_PAGESIZE);
    return (ps > 0 && (size_t)ps > KEEL_CORO_GUARD_SIZE) ? (size_t)ps : KEEL_CORO_GUARD_SIZE;
#endif
}

static keel_coro_t* coro_create(keel_coro_fn_t fn, void* arg) {
    keel_coro_t* c = (keel_coro_t*)calloc(1, sizeof(keel_coro_t));
    if (!c) return NULL;
    c->fn = fn;
    c->arg = arg;
    c->finished = false;
#if defined(_WIN32)
    c->ctx.fiber = CreateFiber(KEEL_CORO_STACK_SIZE, keel_coro_fiber_trampoline, c);
    if (!c->ctx.fiber) {
        free(c);
        return NULL;
    }
    c->stack_base = NULL;
    c->stack_size = KEEL_CORO_STACK_SIZE;
#else
    void* mem = mmap(NULL, KEEL_CORO_STACK_SIZE, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mem == MAP_FAILED) {
        free(c);
        return NULL;
    }
    // Protect bottom page as PROT_NONE stack overflow guard page
    mprotect(mem, coro_guard_size(), PROT_NONE);

    c->stack_base = mem;
    c->stack_size = KEEL_CORO_STACK_SIZE;

#if defined(__x86_64__)
    // Align top of stack to 16 bytes, push return address = keel_coro_trampoline
    uintptr_t top = ((uintptr_t)mem + KEEL_CORO_STACK_SIZE) & ~15ULL;
    top -= 8;  // SysV ABI: rsp % 16 == 8 on entry to function (`ret` pops 8 bytes -> 16-byte aligned)
    *(void**)top = (void*)&keel_coro_trampoline;
    c->ctx.rsp = (void*)top;
#elif defined(__aarch64__) || defined(__arm64__)
    uintptr_t top = ((uintptr_t)mem + KEEL_CORO_STACK_SIZE) & ~15ULL;
    c->ctx.sp = (void*)top;
    c->ctx.lr = (void*)&keel_coro_trampoline;
    c->ctx.fp = NULL;
#endif
#endif
    return c;
}

static void coro_destroy(keel_coro_t* c) {
    if (!c) return;
#if defined(_WIN32)
    if (c->ctx.fiber) {
        DeleteFiber(c->ctx.fiber);
        c->ctx.fiber = NULL;
    }
#else
    if (c->stack_base) {
        // Lazily release physical pages before unmapping
#ifdef MADV_FREE
        size_t guard = coro_guard_size();
        madvise((uint8_t*)c->stack_base + guard,
                c->stack_size - guard, MADV_FREE);
#endif
        munmap(c->stack_base, c->stack_size);
    }
#endif
    free(c);
}

void keel_coro_yield(void) {
#if defined(_WIN32)
    if (g_current_coro && g_sched_ctx.fiber) {
        SwitchToFiber(g_sched_ctx.fiber);
    }
#elif defined(__x86_64__) || defined(__aarch64__) || defined(__arm64__)
    if (g_current_coro) {
        keel_ctx_switch(&g_current_coro->ctx, &g_sched_ctx);
    }
#endif
}

void keel_task_mgr_init(keel_task_mgr_t* mgr, keel_conc_mode_t mode, size_t max_tasks) {
    memset(mgr, 0, sizeof(*mgr));
    mgr->mode = mode;
    mgr->max_tasks = (max_tasks > 0 && max_tasks <= 256) ? max_tasks : 256;
}

keel_spawn_err_t keel_task_mgr_spawn(keel_task_mgr_t* mgr, keel_coro_fn_t fn, void* arg) {
    if (!mgr || mgr->shutting_down) return KEEL_SPAWN_SHUTTING_DOWN;
    if (mgr->active_tasks >= mgr->max_tasks || mgr->q_count >= 256) return KEEL_SPAWN_OVERLOADED;
    keel_coro_t* c = coro_create(fn, arg);
    if (!c) return KEEL_SPAWN_OVERLOADED;
    mgr->queue[mgr->q_tail] = c;
    mgr->q_tail = (mgr->q_tail + 1) % 256;
    ++mgr->q_count;
    ++mgr->active_tasks;
    return KEEL_SPAWN_OK;
}

void keel_task_mgr_run_all(keel_task_mgr_t* mgr) {
    if (!mgr) return;
#if defined(_WIN32)
    bool converted = false;
    if (!IsThreadAFiber()) {
        g_sched_ctx.fiber = ConvertThreadToFiber(NULL);
        converted = (g_sched_ctx.fiber != NULL);
    } else {
        g_sched_ctx.fiber = GetCurrentFiber();
    }
#endif
    while (mgr->q_count > 0) {
        keel_coro_t* c = mgr->queue[mgr->q_head];
        mgr->q_head = (mgr->q_head + 1) % 256;
        --mgr->q_count;

        g_current_coro = c;
#if defined(_WIN32)
        if (c->ctx.fiber && g_sched_ctx.fiber) {
            SwitchToFiber(c->ctx.fiber);
        } else {
            c->fn(c->arg);
            c->finished = true;
        }
#elif defined(__x86_64__) || defined(__aarch64__) || defined(__arm64__)
        keel_ctx_switch(&g_sched_ctx, &c->ctx);
#else
        c->fn(c->arg);
        c->finished = true;
#endif
        g_current_coro = NULL;

        if (c->finished) {
            coro_destroy(c);
            if (mgr->active_tasks > 0) --mgr->active_tasks;
        } else {
            mgr->queue[mgr->q_tail] = c;
            mgr->q_tail = (mgr->q_tail + 1) % 256;
            ++mgr->q_count;
        }
    }
#if defined(_WIN32)
    if (converted) {
        ConvertFiberToThread();
        g_sched_ctx.fiber = NULL;
    }
#endif
}

void keel_task_mgr_shutdown(keel_task_mgr_t* mgr) {
    if (!mgr) return;
    mgr->shutting_down = true;
    keel_task_mgr_run_all(mgr);
}

void keel_chan_i64_init(keel_chan_i64_t* ch, size_t cap) {
    memset(ch, 0, sizeof(*ch));
    ch->cap = cap > 0 ? cap : 1;
    ch->buf = (int64_t*)calloc(ch->cap, sizeof(int64_t));
}

void keel_chan_i64_free(keel_chan_i64_t* ch) {
    free(ch->buf);
    memset(ch, 0, sizeof(*ch));
}

bool keel_chan_i64_try_send(keel_chan_i64_t* ch, int64_t val) {
    if (!ch || ch->count >= ch->cap) return false;
    ch->buf[ch->tail] = val;
    ch->tail = (ch->tail + 1) % ch->cap;
    ++ch->count;
    return true;
}

bool keel_chan_i64_try_recv(keel_chan_i64_t* ch, int64_t* out) {
    if (!ch || ch->count == 0) return false;
    if (out) *out = ch->buf[ch->head];
    ch->head = (ch->head + 1) % ch->cap;
    --ch->count;
    return true;
}

#include <stdatomic.h>

static memory_order keel_to_c11_order(keel_mem_order_t o) {
    switch (o) {
        case KEEL_MEM_RELAXED: return memory_order_relaxed;
        case KEEL_MEM_ACQUIRE: return memory_order_acquire;
        case KEEL_MEM_RELEASE: return memory_order_release;
        case KEEL_MEM_ACQ_REL: return memory_order_acq_rel;
        default: return memory_order_seq_cst;
    }
}

keel_task_stats_t keel_task_mgr_stats(const keel_task_mgr_t* mgr) {
    keel_task_stats_t st = {0, 0, 0, 0};
    if (mgr) {
        st.active_tasks = mgr->active_tasks;
        st.spawned_total = mgr->q_count + mgr->active_tasks;
    }
    return st;
}

int64_t keel_atomic_i64_load(const keel_atomic_i64_t* a, keel_mem_order_t order) {
    return atomic_load_explicit((const _Atomic int64_t*)&a->value, keel_to_c11_order(order));
}

void keel_atomic_i64_store(keel_atomic_i64_t* a, int64_t val, keel_mem_order_t order) {
    atomic_store_explicit((_Atomic int64_t*)&a->value, val, keel_to_c11_order(order));
}

int64_t keel_atomic_i64_fetch_add(keel_atomic_i64_t* a, int64_t delta, keel_mem_order_t order) {
    return atomic_fetch_add_explicit((_Atomic int64_t*)&a->value, delta, keel_to_c11_order(order));
}

bool keel_atomic_i64_cas(keel_atomic_i64_t* a, int64_t* expected, int64_t desired, keel_mem_order_t order) {
    return atomic_compare_exchange_strong_explicit(
        (_Atomic int64_t*)&a->value, expected, desired,
        keel_to_c11_order(order), memory_order_relaxed);
}

void keel_mutex_init(keel_mutex_t* m) {
    m->locked = 0;
    m->poisoned = false;
}

bool keel_mutex_lock(keel_mutex_t* m) {
    if (m->poisoned) return false;
    int32_t expected = 0;
    while (!atomic_compare_exchange_weak_explicit(
        (_Atomic int32_t*)&m->locked, &expected, 1, memory_order_acquire, memory_order_relaxed)) {
        if (m->poisoned) return false;
        expected = 0;
        keel_coro_yield();
    }
    return !m->poisoned;
}

void keel_mutex_unlock(keel_mutex_t* m) {
    atomic_store_explicit((_Atomic int32_t*)&m->locked, 0, memory_order_release);
}

void keel_mutex_mark_poisoned(keel_mutex_t* m) {
    m->poisoned = true;
    atomic_store_explicit((_Atomic int32_t*)&m->locked, 0, memory_order_release);
}

void keel_rwlock_init(keel_rwlock_t* rw) {
    rw->state = 0;
    rw->poisoned = false;
}

bool keel_rwlock_read_lock(keel_rwlock_t* rw) {
    if (rw->poisoned) return false;
    for (;;) {
        if (rw->poisoned) return false;
        int32_t cur = atomic_load_explicit((_Atomic int32_t*)&rw->state, memory_order_acquire);
        if (cur >= 0 && atomic_compare_exchange_weak_explicit(
                (_Atomic int32_t*)&rw->state, &cur, cur + 1, memory_order_acquire, memory_order_relaxed)) {
            return true;
        }
        keel_coro_yield();
    }
}

void keel_rwlock_read_unlock(keel_rwlock_t* rw) {
    atomic_fetch_sub_explicit((_Atomic int32_t*)&rw->state, 1, memory_order_release);
}

bool keel_rwlock_write_lock(keel_rwlock_t* rw) {
    if (rw->poisoned) return false;
    int32_t expected = 0;
    while (!atomic_compare_exchange_weak_explicit(
        (_Atomic int32_t*)&rw->state, &expected, -1, memory_order_acquire, memory_order_relaxed)) {
        if (rw->poisoned) return false;
        expected = 0;
        keel_coro_yield();
    }
    return !rw->poisoned;
}

void keel_rwlock_write_unlock(keel_rwlock_t* rw) {
    atomic_store_explicit((_Atomic int32_t*)&rw->state, 0, memory_order_release);
}

void keel_rwlock_mark_poisoned(keel_rwlock_t* rw) {
    rw->poisoned = true;
    atomic_store_explicit((_Atomic int32_t*)&rw->state, 0, memory_order_release);
}
