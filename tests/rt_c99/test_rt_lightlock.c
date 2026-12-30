#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif

#include "rt_lightlock.h"

#include <assert.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#if defined(__linux__) || defined(__APPLE__)
_Static_assert(sizeof(keel_lightlock_t) == 4, "lightlock must be 4 bytes on Linux/macOS");
_Static_assert(_Alignof(keel_lightlock_t) == 4, "lightlock must be 4-byte aligned on Linux/macOS");
#elif defined(_WIN32)
_Static_assert(sizeof(keel_lightlock_t) <= sizeof(void*), "lightlock must fit pointer on Windows");
#endif

/* Verify explicit KEEL_LIGHTLOCK_INIT and (on zero-init OS backends) BSS storage. */
static keel_lightlock_t g_static_lock = KEEL_LIGHTLOCK_INIT;
#if !defined(KEEL_LIGHTLOCK_BACKEND_PTHREAD)
static keel_lightlock_t g_bss_lock;
#endif

static uint64_t mono_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) abort();
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static void sleep_us(unsigned us) {
    struct timespec ts = { .tv_sec = us / 1000000u, .tv_nsec = (long)(us % 1000000u) * 1000L };
    nanosleep(&ts, NULL);
}

#define CHECK(expr)                                                                   \
    do {                                                                              \
        if (!(expr)) {                                                                \
            fprintf(stderr, "CHECK failed at line %d: %s\n", __LINE__, #expr);        \
            abort();                                                                  \
        }                                                                             \
    } while (0)

/* ---- Test 1: Zero-init, basic lock/unlock, trylock semantics ---- */
typedef struct {
    keel_lightlock_t* lock;
    atomic_bool holder_ready;
    atomic_bool release_holder;
    atomic_bool contender_trylock_ok;
} trylock_ctx_t;

static void* trylock_holder(void* arg) {
    trylock_ctx_t* ctx = (trylock_ctx_t*)arg;
    keel_lightlock_lock(ctx->lock);
    atomic_store_explicit(&ctx->holder_ready, true, memory_order_release);
    while (!atomic_load_explicit(&ctx->release_holder, memory_order_acquire)) {
        sleep_us(200);
    }
    keel_lightlock_unlock(ctx->lock);
    return NULL;
}

static void* trylock_contender(void* arg) {
    trylock_ctx_t* ctx = (trylock_ctx_t*)arg;
    while (!atomic_load_explicit(&ctx->holder_ready, memory_order_acquire)) {
        sched_yield();
    }
    bool got = keel_lightlock_trylock(ctx->lock);
    if (got) keel_lightlock_unlock(ctx->lock);
    atomic_store_explicit(&ctx->contender_trylock_ok, got, memory_order_release);
    return NULL;
}

static void test_basic_and_trylock(void) {
    /* Static KEEL_LIGHTLOCK_INIT */
    CHECK(keel_lightlock_trylock(&g_static_lock));
    CHECK(!keel_lightlock_trylock(&g_static_lock));
    keel_lightlock_unlock(&g_static_lock);
    keel_lightlock_lock(&g_static_lock);
    keel_lightlock_unlock(&g_static_lock);

#if !defined(KEEL_LIGHTLOCK_BACKEND_PTHREAD)
    /* Zero-initialized BSS */
    CHECK(keel_lightlock_trylock(&g_bss_lock));
    CHECK(!keel_lightlock_trylock(&g_bss_lock));
    keel_lightlock_unlock(&g_bss_lock);
#endif

    /* Stack init + destroy */
    keel_lightlock_t local;
    CHECK(keel_lightlock_init(&local));
    keel_lightlock_lock(&local);
    CHECK(!keel_lightlock_trylock(&local));
    keel_lightlock_unlock(&local);
    CHECK(keel_lightlock_trylock(&local));
    keel_lightlock_unlock(&local);

    /* Cross-thread trylock must fail while held by another thread */
    trylock_ctx_t ctx = {
        .lock = &local,
        .holder_ready = false,
        .release_holder = false,
        .contender_trylock_ok = true,
    };
    pthread_t t_hold, t_try;
    CHECK(pthread_create(&t_hold, NULL, trylock_holder, &ctx) == 0);
    CHECK(pthread_create(&t_try, NULL, trylock_contender, &ctx) == 0);
    CHECK(pthread_join(t_try, NULL) == 0);
    CHECK(!atomic_load_explicit(&ctx.contender_trylock_ok, memory_order_acquire));
    atomic_store_explicit(&ctx.release_holder, true, memory_order_release);
    CHECK(pthread_join(t_hold, NULL) == 0);

    CHECK(keel_lightlock_trylock(&local));
    keel_lightlock_unlock(&local);
    keel_lightlock_destroy(&local);

    printf("[PASS] test_basic_and_trylock (sizeof=%zu, align=%zu)\n",
           sizeof(keel_lightlock_t), _Alignof(keel_lightlock_t));
}

/* ---- Test 2: 8-thread x 200,000-op high-contention invariant storm ---- */
enum {
    STORM_THREADS = 8,
    STORM_ITERS   = 200000,
    MIXED_THREADS = 8,
    MIXED_ITERS   = 2000,
};

typedef struct {
    keel_lightlock_t lock;
    volatile uint64_t a;
    volatile uint64_t b;
    volatile uint64_t c;
    volatile uint64_t d;
} invariant_state_t;

static void check_and_bump(invariant_state_t* s) {
    uint64_t a = s->a;
    uint64_t b = s->b;
    uint64_t c = s->c;
    uint64_t d = s->d;
    if (a != b || c != (a ^ UINT64_C(0xA5A5A5A5A5A5A5A5)) || d != (a + b)) {
        fprintf(stderr, "INVARIANT BREACH: a=%llu b=%llu c=%llu d=%llu\n",
                (unsigned long long)a, (unsigned long long)b,
                (unsigned long long)c, (unsigned long long)d);
        abort();
    }
    uint64_t next = a + 1;
    s->a = next;
    s->c = next ^ UINT64_C(0xA5A5A5A5A5A5A5A5);
    s->b = next;
    s->d = next + next;
}

typedef struct {
    invariant_state_t* state;
    uint32_t tid;
    atomic_bool* go;
    uint64_t ops;
} storm_arg_t;

static void* storm_worker(void* arg) {
    storm_arg_t* w = (storm_arg_t*)arg;
    while (!atomic_load_explicit(w->go, memory_order_acquire)) {
        sched_yield();
    }
    for (uint64_t i = 0; i < w->ops; ++i) {
        keel_lightlock_lock(&w->state->lock);
        check_and_bump(w->state);
        keel_lightlock_unlock(&w->state->lock);
    }
    return NULL;
}

static void test_high_contention_storm(void) {
    invariant_state_t state = {
        .lock = KEEL_LIGHTLOCK_INIT,
        .a = 0,
        .b = 0,
        .c = UINT64_C(0xA5A5A5A5A5A5A5A5),
        .d = 0,
    };
    atomic_bool go = false;
    pthread_t threads[STORM_THREADS];
    storm_arg_t args[STORM_THREADS];
    for (unsigned i = 0; i < STORM_THREADS; ++i) {
        args[i] = (storm_arg_t){ &state, i, &go, STORM_ITERS };
        CHECK(pthread_create(&threads[i], NULL, storm_worker, &args[i]) == 0);
    }
    uint64_t t0 = mono_ns();
    atomic_store_explicit(&go, true, memory_order_release);
    for (unsigned i = 0; i < STORM_THREADS; ++i) {
        CHECK(pthread_join(threads[i], NULL) == 0);
    }
    uint64_t elapsed_ns = mono_ns() - t0;
    uint64_t expected = (uint64_t)STORM_THREADS * STORM_ITERS;
    CHECK(state.a == expected);
    CHECK(state.b == expected);
    CHECK(state.c == (expected ^ UINT64_C(0xA5A5A5A5A5A5A5A5)));
    CHECK(state.d == expected * 2);
    keel_lightlock_destroy(&state.lock);
    printf("[PASS] test_high_contention_storm (%d threads x %d ops = %llu, %.1f ms)\n",
           STORM_THREADS, STORM_ITERS, (unsigned long long)expected,
           (double)elapsed_ns / 1e6);
}

/* ---- Test 3: Mixed short/long critical sections + trylock (lost-wakeup stress) ---- */
static _Atomic uint64_t g_mixed_done;

static void* mixed_worker(void* arg) {
    storm_arg_t* w = (storm_arg_t*)arg;
    uint32_t rng = 0x9e3779b9u ^ (w->tid + 1u) * 0x85ebca6bu;
    while (!atomic_load_explicit(w->go, memory_order_acquire)) {
        sched_yield();
    }
    for (uint64_t i = 0; i < w->ops; ++i) {
        rng = rng * 1664525u + 1013904223u;
        bool use_try = (rng & 7u) == 0u;
        if (use_try) {
            if (keel_lightlock_trylock(&w->state->lock)) {
                check_and_bump(w->state);
                if ((rng & 31u) == 0u) sleep_us(50);
                keel_lightlock_unlock(&w->state->lock);
                continue;
            }
        }
        keel_lightlock_lock(&w->state->lock);
        check_and_bump(w->state);
        if ((rng & 63u) == 0u) sleep_us(150);
        else if ((rng & 15u) == 0u) sched_yield();
        keel_lightlock_unlock(&w->state->lock);
    }
    atomic_fetch_add_explicit(&g_mixed_done, 1, memory_order_release);
    return NULL;
}

static void test_mixed_wait_wake_stress(void) {
    invariant_state_t state = {
        .lock = KEEL_LIGHTLOCK_INIT,
        .a = 0,
        .b = 0,
        .c = UINT64_C(0xA5A5A5A5A5A5A5A5),
        .d = 0,
    };
    atomic_store_explicit(&g_mixed_done, 0, memory_order_relaxed);
    atomic_bool go = false;
    pthread_t threads[MIXED_THREADS];
    storm_arg_t args[MIXED_THREADS];
    for (unsigned i = 0; i < MIXED_THREADS; ++i) {
        args[i] = (storm_arg_t){ &state, i, &go, MIXED_ITERS };
        CHECK(pthread_create(&threads[i], NULL, mixed_worker, &args[i]) == 0);
    }
    uint64_t deadline = mono_ns() + UINT64_C(15000000000);
    atomic_store_explicit(&go, true, memory_order_release);
    while (atomic_load_explicit(&g_mixed_done, memory_order_acquire) < MIXED_THREADS) {
        if (mono_ns() > deadline) {
            fprintf(stderr, "TIMEOUT: possible lost wakeup (%llu/%d done)\n",
                    (unsigned long long)atomic_load(&g_mixed_done), MIXED_THREADS);
            abort();
        }
        sleep_us(1000);
    }
    for (unsigned i = 0; i < MIXED_THREADS; ++i) {
        CHECK(pthread_join(threads[i], NULL) == 0);
    }
    uint64_t expected = (uint64_t)MIXED_THREADS * MIXED_ITERS;
    CHECK(state.a == expected);
    CHECK(state.b == expected);
    CHECK(state.c == (expected ^ UINT64_C(0xA5A5A5A5A5A5A5A5)));
    CHECK(state.d == expected * 2);
    keel_lightlock_destroy(&state.lock);
    printf("[PASS] test_mixed_wait_wake_stress (%d threads x %d ops = %llu)\n",
           MIXED_THREADS, MIXED_ITERS, (unsigned long long)expected);
}

#if !defined(KEEL_LIGHTLOCK_SKIP_BENCH)
/* ---- Benchmark: keel_lightlock_t vs pthread_mutex_t ---- */
typedef struct {
    keel_lightlock_t* ll;
    pthread_mutex_t* pm;
    atomic_bool* go;
    uint64_t* counter;
    uint64_t ops;
} bench_arg_t;

static void* bench_ll_worker(void* arg) {
    bench_arg_t* b = (bench_arg_t*)arg;
    while (!atomic_load_explicit(b->go, memory_order_acquire)) sched_yield();
    for (uint64_t i = 0; i < b->ops; ++i) {
        keel_lightlock_lock(b->ll);
        ++(*b->counter);
        keel_lightlock_unlock(b->ll);
    }
    return NULL;
}

static void* bench_pm_worker(void* arg) {
    bench_arg_t* b = (bench_arg_t*)arg;
    while (!atomic_load_explicit(b->go, memory_order_acquire)) sched_yield();
    for (uint64_t i = 0; i < b->ops; ++i) {
        pthread_mutex_lock(b->pm);
        ++(*b->counter);
        pthread_mutex_unlock(b->pm);
    }
    return NULL;
}

static void run_benchmarks(void) {
    const uint64_t uncontended_ops = 2000000;
    const uint64_t contended_ops = 100000;

    keel_lightlock_t ll = KEEL_LIGHTLOCK_INIT;
    pthread_mutex_t pm = PTHREAD_MUTEX_INITIALIZER;
    volatile uint64_t sink = 0;

    uint64_t t0 = mono_ns();
    for (uint64_t i = 0; i < uncontended_ops; ++i) {
        keel_lightlock_lock(&ll);
        ++sink;
        keel_lightlock_unlock(&ll);
    }
    uint64_t ll_uncont_ns = mono_ns() - t0;

    sink = 0;
    t0 = mono_ns();
    for (uint64_t i = 0; i < uncontended_ops; ++i) {
        pthread_mutex_lock(&pm);
        ++sink;
        pthread_mutex_unlock(&pm);
    }
    uint64_t pm_uncont_ns = mono_ns() - t0;

    uint64_t counter = 0;
    atomic_bool go = false;
    pthread_t threads[STORM_THREADS];
    bench_arg_t args[STORM_THREADS];
    for (unsigned i = 0; i < STORM_THREADS; ++i) {
        args[i] = (bench_arg_t){ &ll, &pm, &go, &counter, contended_ops };
        CHECK(pthread_create(&threads[i], NULL, bench_ll_worker, &args[i]) == 0);
    }
    t0 = mono_ns();
    atomic_store_explicit(&go, true, memory_order_release);
    for (unsigned i = 0; i < STORM_THREADS; ++i) CHECK(pthread_join(threads[i], NULL) == 0);
    uint64_t ll_cont_ns = mono_ns() - t0;
    CHECK(counter == (uint64_t)STORM_THREADS * contended_ops);

    counter = 0;
    atomic_store_explicit(&go, false, memory_order_relaxed);
    for (unsigned i = 0; i < STORM_THREADS; ++i) {
        args[i] = (bench_arg_t){ &ll, &pm, &go, &counter, contended_ops };
        CHECK(pthread_create(&threads[i], NULL, bench_pm_worker, &args[i]) == 0);
    }
    t0 = mono_ns();
    atomic_store_explicit(&go, true, memory_order_release);
    for (unsigned i = 0; i < STORM_THREADS; ++i) CHECK(pthread_join(threads[i], NULL) == 0);
    uint64_t pm_cont_ns = mono_ns() - t0;
    CHECK(counter == (uint64_t)STORM_THREADS * contended_ops);

    pthread_mutex_destroy(&pm);
    keel_lightlock_destroy(&ll);

    printf("[BENCH] sizeof(keel_lightlock_t)=%zu vs sizeof(pthread_mutex_t)=%zu\n",
           sizeof(keel_lightlock_t), sizeof(pthread_mutex_t));
    printf("[BENCH] uncontended (%llu ops): lightlock=%.2f ns/op, pthread_mutex=%.2f ns/op\n",
           (unsigned long long)uncontended_ops,
           (double)ll_uncont_ns / (double)uncontended_ops,
           (double)pm_uncont_ns / (double)uncontended_ops);
    printf("[BENCH] contended 8T (%llu total ops): lightlock=%.2f ns/op, pthread_mutex=%.2f ns/op\n",
           (unsigned long long)((uint64_t)STORM_THREADS * contended_ops),
           (double)ll_cont_ns / (double)((uint64_t)STORM_THREADS * contended_ops),
           (double)pm_cont_ns / (double)((uint64_t)STORM_THREADS * contended_ops));
}
#endif

int main(void) {
    test_basic_and_trylock();
    test_high_contention_storm();
    test_mixed_wait_wake_stress();
#if !defined(KEEL_LIGHTLOCK_SKIP_BENCH)
    run_benchmarks();
#endif
    printf("[PASS] test_rt_lightlock all checks passed\n");
    return 0;
}
