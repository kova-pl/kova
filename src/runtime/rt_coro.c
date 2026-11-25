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

#include "keel/runtime/rt_sync.h"

void keel_wait_queue_init(keel_wait_queue_t* q) { memset(q, 0, sizeof(*q)); }

void keel_wait_queue_push(keel_wait_queue_t* q, keel_wait_node_t* node) {
    node->next = NULL;
    node->woken = false;
    if (!q->tail) {
        q->head = q->tail = node;
    } else {
        q->tail->next = node;
        q->tail = node;
    }
    q->count++;
}

bool keel_wait_queue_remove(keel_wait_queue_t* q, keel_wait_node_t* node) {
    keel_wait_node_t* prev = NULL;
    keel_wait_node_t* cur = q->head;
    while (cur) {
        if (cur == node) {
            if (prev) prev->next = cur->next;
            else q->head = cur->next;
            if (q->tail == cur) q->tail = prev;
            cur->next = NULL;
            q->count--;
            return true;
        }
        prev = cur;
        cur = cur->next;
    }
    return false;
}

bool keel_wait_queue_wake_one(keel_wait_queue_t* q) {
    if (!q->head) return false;
    keel_wait_node_t* n = q->head;
    q->head = n->next;
    if (!q->head) q->tail = NULL;
    n->next = NULL;
    q->count--;
    n->woken = true;
    if (n->waker.wake_fn) n->waker.wake_fn(n->waker.carrier_ctx);
    return true;
}

size_t keel_wait_queue_wake_all(keel_wait_queue_t* q) {
    size_t woken = 0;
    while (keel_wait_queue_wake_one(q)) woken++;
    return woken;
}

void keel_oneshot_i64_init(keel_oneshot_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

bool keel_oneshot_i64_send(keel_oneshot_i64_t* ch, int64_t val) {
    if (ch->sent || ch->closed) return false;
    ch->value = val;
    ch->sent = true;
    keel_wait_queue_wake_all(&ch->waiters);
    return true;
}

bool keel_oneshot_i64_try_recv(keel_oneshot_i64_t* ch, int64_t* out) {
    if (!ch->sent) return false;
    if (out) *out = ch->value;
    ch->closed = true;
    return true;
}

void keel_watch_i64_init(keel_watch_i64_t* ch, int64_t initial) {
    memset(ch, 0, sizeof(*ch));
    ch->value = initial;
    ch->version = 1;
}

void keel_watch_i64_send(keel_watch_i64_t* ch, int64_t val) {
    ch->value = val;
    ch->version++;
    keel_wait_queue_wake_all(&ch->waiters);
}

bool keel_watch_i64_changed(const keel_watch_i64_t* ch, uint64_t* last_seen_ver, int64_t* out) {
    if (!last_seen_ver || ch->version == *last_seen_ver) return false;
    *last_seen_ver = ch->version;
    if (out) *out = ch->value;
    return true;
}

void keel_broadcast_i64_init(keel_broadcast_i64_t* ch) { memset(ch, 0, sizeof(*ch)); }

void keel_broadcast_i64_send(keel_broadcast_i64_t* ch, int64_t val) {
    ch->ring[ch->head_seq % KEEL_BROADCAST_CAP] = val;
    ch->head_seq++;
    keel_wait_queue_wake_all(&ch->waiters);
}

keel_bcast_status_t keel_broadcast_i64_try_recv(const keel_broadcast_i64_t* ch, uint64_t* cursor, int64_t* out, uint64_t* skipped) {
    if (!cursor || *cursor >= ch->head_seq) return KEEL_BCAST_EMPTY;
    uint64_t oldest = ch->head_seq > KEEL_BROADCAST_CAP ? (ch->head_seq - KEEL_BROADCAST_CAP) : 0;
    if (*cursor < oldest) {
        if (skipped) *skipped = oldest - *cursor;
        *cursor = oldest;
        return KEEL_BCAST_LAGGED;
    }
    if (out) *out = ch->ring[*cursor % KEEL_BROADCAST_CAP];
    (*cursor)++;
    return KEEL_BCAST_OK;
}

void keel_completion_init(keel_completion_t* c) { memset(c, 0, sizeof(*c)); }
void keel_completion_complete(keel_completion_t* c) {
    c->completed = true;
    keel_wait_queue_wake_all(&c->waiters);
}
bool keel_completion_is_done(const keel_completion_t* c) { return c && c->completed; }

void keel_semaphore_init(keel_semaphore_t* s, int64_t permits) {
    memset(s, 0, sizeof(*s));
    s->permits = permits;
}
bool keel_semaphore_try_acquire(keel_semaphore_t* s) {
    if (s->permits <= 0) return false;
    s->permits--;
    return true;
}
void keel_semaphore_release(keel_semaphore_t* s) {
    s->permits++;
    keel_wait_queue_wake_one(&s->waiters);
}

void keel_upgradable_rwlock_init(keel_upgradable_rwlock_t* rw) { memset(rw, 0, sizeof(*rw)); }
bool keel_upgradable_rwlock_try_read(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || rw->writing) return false;
    rw->readers++;
    return true;
}
void keel_upgradable_rwlock_read_unlock(keel_upgradable_rwlock_t* rw) {
    if (rw->readers > 0) rw->readers--;
}
bool keel_upgradable_rwlock_try_upgradable(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || rw->writing || rw->has_upgrader) return false;
    rw->has_upgrader = true;
    return true;
}
bool keel_upgradable_rwlock_upgrade_to_write(keel_upgradable_rwlock_t* rw) {
    if (rw->poisoned || !rw->has_upgrader || rw->readers > 0) return false;
    rw->has_upgrader = false;
    rw->writing = true;
    return true;
}
void keel_upgradable_rwlock_write_unlock(keel_upgradable_rwlock_t* rw) {
    rw->writing = false;
}

void keel_singleflight_init(keel_singleflight_t* sf) { memset(sf, 0, sizeof(*sf)); }
int64_t keel_singleflight_do(keel_singleflight_t* sf, int64_t key, keel_sf_loader_fn loader, void* ctx, bool* shared) {
    for (size_t i = 0; i < sf->count; ++i) {
        if (sf->entries[i].key == key && sf->entries[i].ready) {
            sf->entries[i].calls++;
            if (shared) *shared = true;
            return sf->entries[i].value;
        }
    }
    int64_t val = loader ? loader(key, ctx) : 0;
    if (sf->count < 32) {
        sf->entries[sf->count++] = (keel_singleflight_entry_t){key, val, true, 1};
    }
    if (shared) *shared = false;
    return val;
}

#include "keel/runtime/rt_conc.h"

void keel_cancel_init(keel_cancel_state_t* cs, keel_cancel_state_t* parent, int64_t deadline_ns) {
    memset(cs, 0, sizeof(*cs));
    cs->parent = parent;
    cs->deadline_ns = deadline_ns;
    if (parent) {
        if (parent->deadline_ns > 0 && (deadline_ns == 0 || parent->deadline_ns < deadline_ns)) {
            cs->deadline_ns = parent->deadline_ns;
        }
        if (parent->canceled) cs->canceled = true;
        if (parent->child_count < KEEL_CANCEL_MAX_CHILDREN) {
            parent->children[parent->child_count++] = cs;
        }
    }
    keel_wait_queue_init(&cs->waiters);
}

void keel_cancel_init_shielded(keel_cancel_state_t* cs, int64_t own_deadline_ns) {
    memset(cs, 0, sizeof(*cs));
    cs->shielded = true;
    cs->parent = NULL;
    cs->deadline_ns = own_deadline_ns;
    keel_wait_queue_init(&cs->waiters);
}

void keel_cancel_trigger(keel_cancel_state_t* cs) {
    if (!cs || cs->canceled) return;
    cs->canceled = true;
    keel_wait_queue_wake_all(&cs->waiters);
    for (size_t i = 0; i < cs->child_count; ++i) {
        if (cs->children[i] && !cs->children[i]->shielded) {
            keel_cancel_trigger(cs->children[i]);
        }
    }
}

bool keel_cancel_is_canceled(const keel_cancel_state_t* cs) {
    if (!cs) return false;
    if (cs->canceled) return true;
    if (!cs->shielded && cs->parent) return keel_cancel_is_canceled(cs->parent);
    return false;
}

void keel_cancel_source_init(keel_cancel_source_t* src) {
    keel_cancel_init(&src->state, NULL, 0);
}
void keel_cancel_source_cancel(keel_cancel_source_t* src) {
    keel_cancel_trigger(&src->state);
}
keel_cancel_state_t* keel_cancel_source_token(keel_cancel_source_t* src) {
    return &src->state;
}

void keel_task_scope_group_init(keel_task_scope_group_t* grp, keel_cancel_state_t* parent, int64_t deadline_ns) {
    memset(grp, 0, sizeof(*grp));
    keel_cancel_init(&grp->root_cancel, parent, deadline_ns);
}

int keel_task_scope_spawn(keel_task_scope_group_t* grp, keel_scoped_task_fn fn, void* arg) {
    if (!grp || grp->task_count >= KEEL_SCOPE_MAX_TASKS) return -1;
    int idx = (int)grp->task_count++;
    keel_scoped_task_t* t = &grp->tasks[idx];
    memset(t, 0, sizeof(*t));
    t->fn = fn;
    t->arg = arg;
    keel_cancel_init(&t->cancel, &grp->root_cancel, grp->root_cancel.deadline_ns);
    return idx;
}

int keel_task_scope_join_all(keel_task_scope_group_t* grp) {
    for (size_t i = 0; i < grp->task_count; ++i) {
        keel_scoped_task_t* t = &grp->tasks[i];
        int rc = t->fn(&t->cancel, t->arg, &t->result);
        t->status = rc;
        t->finished = true;
        if (rc > 0) {
            grp->error_count++;
            if (grp->first_error == 0) grp->first_error = rc;
            if (!grp->fail_fast_triggered) {
                grp->fail_fast_triggered = true;
                keel_cancel_trigger(&grp->root_cancel);  // Immediate Fail-Fast broadcast to siblings!
            }
        }
    }
    return grp->first_error;
}

int keel_task_scope_race(keel_task_scope_group_t* grp, size_t* winner_idx, int64_t* winner_val) {
    bool won = false;
    for (size_t i = 0; i < grp->task_count; ++i) {
        keel_scoped_task_t* t = &grp->tasks[i];
        int rc = t->fn(&t->cancel, t->arg, &t->result);
        t->status = rc;
        t->finished = true;
        if (!won && rc == 0) {
            won = true;
            if (winner_idx) *winner_idx = i;
            if (winner_val) *winner_val = t->result;
            keel_cancel_trigger(&grp->root_cancel);  // Cancel losing branches!
        }
    }
    return won ? 0 : (grp->first_error ? grp->first_error : -1);
}

void keel_supervisor_init(keel_supervisor_t* sup, size_t max_detached) {
    memset(sup, 0, sizeof(*sup));
    sup->max_detached = max_detached;
    keel_task_mgr_init(&sup->mgr, KEEL_CONC_ISOLATED, max_detached);
    keel_cancel_init(&sup->shutdown_cancel, NULL, 0);
}

keel_spawn_err_t keel_supervisor_spawn_detached(keel_supervisor_t* sup, keel_coro_fn_t fn, void* arg) {
    if (sup->stopping) return KEEL_SPAWN_SHUTTING_DOWN;
    if (sup->spawned_detached >= sup->max_detached) return KEEL_SPAWN_OVERLOADED;
    keel_spawn_err_t rc = keel_task_mgr_spawn(&sup->mgr, fn, arg);
    if (rc == KEEL_SPAWN_OK) sup->spawned_detached++;
    return rc;
}

void keel_supervisor_shutdown_and_drain(keel_supervisor_t* sup, keel_chunk_pool_t* pool, void* stuck_chunk) {
    sup->stopping = true;
    keel_cancel_trigger(&sup->shutdown_cancel);
    keel_task_mgr_run_all(&sup->mgr);
    keel_task_mgr_shutdown(&sup->mgr);
    if (pool && stuck_chunk) {
        keel_chunk_pool_freeze_64k(pool, stuck_chunk);
        sup->frozen_chunk_alerts++;
    }
}
