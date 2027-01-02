#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

const char* keel_mem_sys_pal_name(void);
void* keel_mem_sys_pal_alloc(size_t align, size_t bytes);
void* keel_mem_sys_pal_realloc(void* ptr, size_t old_bytes, size_t align, size_t new_bytes);
void keel_mem_sys_pal_free(void* ptr, size_t align);

#ifndef EXPECT_ALLOCATOR_NAME
#define EXPECT_ALLOCATOR_NAME "system"
#endif

#define ARRAY_COUNT(items) (sizeof(items) / sizeof((items)[0]))

static const size_t k_alignments[] = {1, 2, 4, 8, 16, 32, 64, 128, 256, 4096};

static void check(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "FAIL [%s]: %s\n", keel_mem_sys_pal_name(), message);
    abort();
}

static unsigned char pattern_byte(size_t index) {
    return (unsigned char)((index * 197u + 0x5au) & 0xffu);
}

static void fill_pattern(unsigned char* bytes, size_t begin, size_t end) {
    for (size_t i = begin; i < end; ++i) bytes[i] = pattern_byte(i);
}

static bool pattern_matches(const unsigned char* bytes, size_t size) {
    for (size_t i = 0; i < size; ++i) {
        if (bytes[i] != pattern_byte(i)) return false;
    }
    return true;
}

static void check_aligned(const void* ptr, size_t align) {
    check(ptr != NULL, "allocation succeeds");
    check(((uintptr_t)ptr & (align - 1)) == 0, "allocation meets alignment");
}

static void test_pal_identity(void) {
    const char* name = keel_mem_sys_pal_name();
    check(name != NULL, "allocator name is non-null");
    check(strcmp(name, EXPECT_ALLOCATOR_NAME) == 0, "allocator name matches linked PAL");
}

static void test_alignments_and_realloc(void) {
    for (size_t i = 0; i < ARRAY_COUNT(k_alignments); ++i) {
        const size_t align = k_alignments[i];
        const size_t old_size = align > 2 ? align - 1 : 1;
        const size_t grown_size = align == 1 ? 101 : align * 3 + 1;
        const size_t shrunk_size = align < 4 ? 3 : align + align / 2 + 1;

        unsigned char* p = keel_mem_sys_pal_alloc(align, old_size);
        check_aligned(p, align);
        fill_pattern(p, 0, old_size);
        check(pattern_matches(p, old_size), "initial bytes match");

        unsigned char* grown = keel_mem_sys_pal_realloc(p, old_size, align, grown_size);
        check_aligned(grown, align);
        check(pattern_matches(grown, old_size), "realloc grow preserves bytes");
        fill_pattern(grown, old_size, grown_size);
        check(pattern_matches(grown, grown_size), "grown bytes match");

        unsigned char* shrunk = keel_mem_sys_pal_realloc(grown, grown_size, align, shrunk_size);
        check_aligned(shrunk, align);
        check(pattern_matches(shrunk, shrunk_size), "realloc shrink preserves bytes");
        keel_mem_sys_pal_free(shrunk, align);
    }
    const size_t odd_sizes[] = {1, 3, 7, 15, 17, 31, 65, 257, 4097};
    for (size_t i = 0; i < ARRAY_COUNT(k_alignments); ++i) {
        for (size_t j = 0; j < ARRAY_COUNT(odd_sizes); ++j) {
            const size_t align = k_alignments[i];
            const size_t size = odd_sizes[j];
            unsigned char* p = keel_mem_sys_pal_alloc(align, size);
            check_aligned(p, align);
            fill_pattern(p, 0, size);
            check(pattern_matches(p, size), "odd-size alloc preserves bytes");
            keel_mem_sys_pal_free(p, align);
        }
    }
}

static void test_zero_and_invalid(void) {
    const size_t invalid[] = {0, 3, 6, 12, 48, SIZE_MAX};
    for (size_t i = 0; i < ARRAY_COUNT(k_alignments); ++i) {
        const size_t align = k_alignments[i];
        keel_mem_sys_pal_free(NULL, align);
        check(keel_mem_sys_pal_alloc(align, 0) == NULL, "bytes == 0 returns NULL");
        check(keel_mem_sys_pal_realloc(NULL, 0, align, 0) == NULL, "realloc(NULL, 0) returns NULL");
        void* p = keel_mem_sys_pal_realloc(NULL, 0, align, 37);
        check_aligned(p, align);
        fill_pattern(p, 0, 37);
        check(keel_mem_sys_pal_realloc(p, 37, align, 0) == NULL, "realloc(p, 0) frees and returns NULL");
    }
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        check(keel_mem_sys_pal_alloc(invalid[i], 64) == NULL, "invalid align alloc returns NULL");
        check(keel_mem_sys_pal_realloc(NULL, 0, invalid[i], 64) == NULL, "invalid align realloc(NULL) returns NULL");
    }
    const size_t impossible = SIZE_MAX / 4 * 3;
    unsigned char* p = keel_mem_sys_pal_alloc(64, 37);
    check_aligned(p, 64);
    fill_pattern(p, 0, 37);
    for (size_t i = 0; i < ARRAY_COUNT(invalid); ++i) {
        check(keel_mem_sys_pal_realloc(p, 37, invalid[i], 128) == NULL, "invalid align realloc preserves p");
        check(pattern_matches(p, 37), "bytes preserved after invalid align");
    }
    check(keel_mem_sys_pal_realloc(p, 37, 64, impossible) == NULL, "impossible realloc returns NULL");
    check(pattern_matches(p, 37), "bytes preserved after impossible realloc");
    keel_mem_sys_pal_free(p, 64);

    p = keel_mem_sys_pal_alloc(4096, 37);
    check_aligned(p, 4096);
    fill_pattern(p, 0, 37);
    check(keel_mem_sys_pal_alloc(4096, SIZE_MAX) == NULL, "over-aligned SIZE_MAX alloc returns NULL");
    check(keel_mem_sys_pal_realloc(p, 37, 4096, SIZE_MAX) == NULL, "over-aligned SIZE_MAX realloc returns NULL");
    check(pattern_matches(p, 37), "bytes preserved after over-aligned SIZE_MAX");
    keel_mem_sys_pal_free(p, 4096);

    p = keel_mem_sys_pal_alloc(8, 37);
    check_aligned(p, 8);
    fill_pattern(p, 0, 37);
    check(keel_mem_sys_pal_realloc(p, 37, 8, SIZE_MAX - 64) == NULL, "ordinary SIZE_MAX-64 realloc returns NULL");
    check(pattern_matches(p, 37), "bytes preserved after ordinary failure");
    keel_mem_sys_pal_free(p, 8);
}

enum {
    BENCH_THREADS = 8,
    BENCH_OPS_PER_THREAD = 200000,
    RING_SIZE = 64,
};

typedef struct {
    unsigned id;
    uint64_t checksum;
} worker_arg_t;

static void* stress_worker(void* raw) {
    worker_arg_t* arg = (worker_arg_t*)raw;
    void* slots[RING_SIZE];
    size_t sizes[RING_SIZE];
    size_t aligns[RING_SIZE];
    memset(slots, 0, sizeof(slots));
    memset(sizes, 0, sizeof(sizes));
    memset(aligns, 0, sizeof(aligns));

    uint64_t rng = 0x9e3779b97f4a7c15ULL ^ ((uint64_t)(arg->id + 1) * 0xbf58476d1ce4e5b9ULL);
    uint64_t sum = 0;

    for (size_t op = 0; op < BENCH_OPS_PER_THREAD; ++op) {
        rng = rng * 6364136223846793005ULL + 1442695040888963407ULL;
        size_t idx = (size_t)((rng >> 16) & (RING_SIZE - 1));
        size_t size = 16u + (size_t)((rng >> 24) & 255u);
        size_t align = ((rng >> 32) & 15u) == 0 ? 64u : 8u;

        if (slots[idx] == NULL) {
            unsigned char* p = keel_mem_sys_pal_alloc(align, size);
            check_aligned(p, align);
            p[0] = (unsigned char)(op & 0xffu);
            p[size - 1] = (unsigned char)((op ^ arg->id) & 0xffu);
            slots[idx] = p;
            sizes[idx] = size;
            aligns[idx] = align;
        } else if (((rng >> 40) & 3u) == 0) {
            unsigned char* old_p = (unsigned char*)slots[idx];
            unsigned char first = old_p[0];
            size_t new_size = sizes[idx] + 32u;
            unsigned char* np = keel_mem_sys_pal_realloc(old_p, sizes[idx], aligns[idx], new_size);
            check_aligned(np, aligns[idx]);
            check(np[0] == first, "stress realloc preserved byte 0");
            np[new_size - 1] = first;
            slots[idx] = np;
            sizes[idx] = new_size;
        } else {
            unsigned char* p = (unsigned char*)slots[idx];
            sum += p[0];
            keel_mem_sys_pal_free(p, aligns[idx]);
            slots[idx] = NULL;
            sizes[idx] = 0;
            aligns[idx] = 0;
        }
    }
    for (size_t i = 0; i < RING_SIZE; ++i) {
        if (slots[i] != NULL) {
            sum += ((unsigned char*)slots[i])[0];
            keel_mem_sys_pal_free(slots[i], aligns[i]);
        }
    }
    arg->checksum = sum;
    return NULL;
}

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

int main(int argc, char** argv) {
    bool bench = (argc > 1 && strcmp(argv[1], "--bench") == 0);
    test_pal_identity();
    test_alignments_and_realloc();
    test_zero_and_invalid();

    pthread_t threads[BENCH_THREADS];
    worker_arg_t args[BENCH_THREADS];
    uint64_t t0 = now_ns();
    for (unsigned i = 0; i < BENCH_THREADS; ++i) {
        args[i].id = i;
        args[i].checksum = 0;
        check(pthread_create(&threads[i], NULL, stress_worker, &args[i]) == 0, "pthread_create");
    }
    uint64_t total_sum = 0;
    for (unsigned i = 0; i < BENCH_THREADS; ++i) {
        check(pthread_join(threads[i], NULL) == 0, "pthread_join");
        total_sum += args[i].checksum;
    }
    uint64_t elapsed_ns = now_ns() - t0;
    double elapsed_ms = (double)elapsed_ns / 1e6;
    double total_ops = (double)BENCH_THREADS * (double)BENCH_OPS_PER_THREAD;
    double mops = (elapsed_ns > 0) ? (total_ops / ((double)elapsed_ns / 1e3)) : 0.0;
    if (bench) {
        printf("allocator=%s threads=%d ops_per_thread=%d total_ops=%d elapsed_ms=%.2f mops=%.2f checksum=%llu\n",
               keel_mem_sys_pal_name(), BENCH_THREADS, BENCH_OPS_PER_THREAD,
               BENCH_THREADS * BENCH_OPS_PER_THREAD, elapsed_ms, mops,
               (unsigned long long)total_sum);
    } else {
        printf("PASS allocator=%s threads=%d ops_per_thread=%d elapsed_ms=%.2f\n",
               keel_mem_sys_pal_name(), BENCH_THREADS, BENCH_OPS_PER_THREAD, elapsed_ms);
    }
    return 0;
}
