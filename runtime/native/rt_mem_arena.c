#if !defined(KEEL_WASM_MINIMAL) && defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "rt_mem_internal.h"
#include "rt_mem_handle.h"

static KEEL_RT_ATOMIC(uint64_t) last_resource_incarnation;

KEEL_WASM_ABI uint64_t keel_resource_next_incarnation(void) {
    uint64_t last = keel_rt_atomic_load(&last_resource_incarnation, memory_order_relaxed);
    do {
        if (last == UINT64_MAX) {
            keel_trap(KEEL_RT_TRAP_TEXT("resource incarnation counter exhausted"));
        }
    } while (!keel_rt_atomic_cas_weak(&last_resource_incarnation, &last, last + 1,
                                     memory_order_relaxed, memory_order_relaxed));
    return last + 1;
}

#if defined(KEEL_NATIVE_ARENA_OBS) && !defined(__APPLE__) && !defined(_WIN32)
#if defined(__GLIBC__)
#include <execinfo.h>
#else
#include <unwind.h>
#endif
#endif

#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_test.h"
#include "keel/runtime/rt_types.h"

#include <inttypes.h>
#include <stdio.h>

#if defined(__APPLE__)
#include <mach/mach.h>
#endif
#if defined(__APPLE__) || defined(__linux__)
#include <dlfcn.h>
#include <sys/resource.h>
#endif

#if defined(__linux__)
#include <errno.h>
#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#endif

static KEEL_RT_ATOMIC(bool) perf_enabled;
static KEEL_RT_ATOMIC(uint64_t) perf_totals[KEEL_PERF_EVENT_COUNT];
static KEEL_RT_ATOMIC(uint64_t) perf_frame_peak;
static KEEL_RT_ATOMIC(uint64_t) perf_heap_alloc_start;

void keel_perf_count(keel_perf_event_t event, uint64_t amount) {
    if (keel_rt_atomic_load(&perf_enabled, memory_order_relaxed)) {
        keel_rt_atomic_add(&perf_totals[event], amount, memory_order_relaxed);
    }
}

void keel_perf_record_frame_size(size_t bytes) {
    if (!keel_rt_atomic_load(&perf_enabled, memory_order_relaxed)) return;
    uint64_t peak = keel_rt_atomic_load(&perf_frame_peak, memory_order_relaxed);
    while (bytes > peak &&
           !keel_rt_atomic_cas_weak(&perf_frame_peak, &peak, (uint64_t)bytes,
                                    memory_order_relaxed, memory_order_relaxed)) {}
}

void keel_perf_counters_reset(void) {
    for (size_t i = 0; i < KEEL_PERF_EVENT_COUNT; ++i) {
        keel_rt_atomic_store(&perf_totals[i], 0, memory_order_relaxed);
    }
    keel_rt_atomic_store(&perf_frame_peak, 0, memory_order_relaxed);
    keel_rt_atomic_store(&perf_heap_alloc_start, (uint64_t)keel_rt_audit_alloc_total(), memory_order_relaxed);
    keel_rt_atomic_store(&perf_enabled, true, memory_order_relaxed);
}

void keel_perf_counters_snapshot(keel_perf_counters_t* out) {
#define KEEL_PERF_READ(name) out->name = keel_rt_atomic_load(&perf_totals[KEEL_PERF_##name], memory_order_relaxed);
    KEEL_PERF_EVENT_TOTALS(KEEL_PERF_READ)
#undef KEEL_PERF_READ
    out->stackless_frame_bytes_peak = keel_rt_atomic_load(&perf_frame_peak, memory_order_relaxed);
    out->heap_alloc_total = (uint64_t)keel_rt_audit_alloc_total() -
        keel_rt_atomic_load(&perf_heap_alloc_start, memory_order_relaxed);
    out->cold_err_live_final = keel_cold_err_live_count();
    out->heap_live_bytes_final = keel_rt_audit_live_bytes();
    out->heap_live_handles_final = keel_rt_audit_live_handles();
}

int keel_perf_counters_format_json(const keel_perf_counters_t* snap, char* out, size_t cap) {
#define KEEL_PERF_JSON_UNSIGNED(name) "\"" #name "\":%" PRIu64 ","
#define KEEL_PERF_JSON_VALUE(name) snap->name,
    return snprintf(out, cap, "{" KEEL_PERF_TOTALS(KEEL_PERF_JSON_UNSIGNED)
                    KEEL_PERF_PEAKS(KEEL_PERF_JSON_UNSIGNED)
                    "\"cold_err_live_final\":%" PRId64 ",\"heap_live_bytes_final\":%" PRId64
                    ",\"heap_live_handles_final\":%" PRId64 "}",
                    KEEL_PERF_TOTALS(KEEL_PERF_JSON_VALUE) KEEL_PERF_PEAKS(KEEL_PERF_JSON_VALUE)
                    snap->cold_err_live_final, snap->heap_live_bytes_final, snap->heap_live_handles_final);
#undef KEEL_PERF_JSON_VALUE
#undef KEEL_PERF_JSON_UNSIGNED
}

#if !defined(__wasm__)
#include "keel/runtime/rt_debug.h"
#include "rt_bench_native.h"

// The linker pulls these hooks only for an instrumented benchmark executable.
#if defined(__APPLE__) || defined(__linux__)
extern void keel_bench_native_start(void) __attribute__((weak));
extern void keel_bench_native_snapshot(keel_bench_native_snapshot_t* snapshot) __attribute__((weak));
extern int keel_bench_native_dump(FILE* file, const keel_bench_native_snapshot_t* snapshot) __attribute__((weak));
extern void keel_bench_profile_start(void) __attribute__((weak));
extern int keel_bench_profile_dump(FILE* file, const keel_debug_image_record_t* image) __attribute__((weak));
#endif

static const char* perf_pmu_reason;

static bool perf_write_image(FILE* output) {
    keel_debug_image_record_t images[KEEL_CRASH_MAX_IMAGES];
    const size_t count = keel_debug_snapshot_images(images, KEEL_CRASH_MAX_IMAGES);
    const keel_debug_image_record_t* main_image = NULL;
    bool ok = true;
    for (size_t i = 0; i < count; ++i) {
        if (!(images[i].flags & KEEL_DEBUG_IMAGE_MAIN)) continue;
        main_image = &images[i];
        const char* id = images[i].build_id;
        if (*id && id[strspn(id, "0123456789abcdefABCDEF")] == '\0') {
            ok = fprintf(output, ",\"build_id\":\"%s\"", id) >= 0;
        }
        break;
    }
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_profile_dump) ok &= keel_bench_profile_dump(output, main_image) >= 0;
#else
    (void)main_image;
#endif
    return ok;
}

#if defined(__linux__)
static int perf_pmu_fd = -1;

static void perf_pmu_start(void) {
    struct perf_event_attr event = {
        .type = PERF_TYPE_HARDWARE,
        .size = sizeof(event),
        .config = PERF_COUNT_HW_INSTRUCTIONS,
        .read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING,
        .disabled = 1,
        .exclude_kernel = 1,
        .exclude_hv = 1,
    };
    perf_pmu_fd = (int)syscall(SYS_perf_event_open, &event, 0, -1, -1, PERF_FLAG_FD_CLOEXEC);
    if (perf_pmu_fd < 0) {
        perf_pmu_reason = errno == EACCES || errno == EPERM
            ? "perf_event_open permission denied" : "perf_event_open could not open instructions event";
    } else if (ioctl(perf_pmu_fd, PERF_EVENT_IOC_ENABLE, 0) < 0) {
        close(perf_pmu_fd);
        perf_pmu_fd = -1;
        perf_pmu_reason = "could not enable instructions event";
    }
}

static bool perf_pmu_stop(uint64_t* instructions) {
    if (perf_pmu_fd < 0) return false;
    struct { uint64_t count, enabled, running; } measurement;
    const int stopped = ioctl(perf_pmu_fd, PERF_EVENT_IOC_DISABLE, 0);
    const ssize_t size = read(perf_pmu_fd, &measurement, sizeof(measurement));
    close(perf_pmu_fd);
    perf_pmu_fd = -1;
    if (stopped != 0 || size != sizeof(measurement)) {
        perf_pmu_reason = "could not read instructions event";
        return false;
    }
    if (!measurement.running || measurement.running != measurement.enabled) {
        perf_pmu_reason = "instructions event did not run for the entire window";
        return false;
    }
    *instructions = measurement.count;
    perf_pmu_reason = "instructions event already read";
    return true;
}
#endif
#endif

int keel_perf_counters_dump_env(void) {
#if defined(__wasm__)
    return 0;
#else
    const char* path = getenv("KEEL_BENCH_COUNTERS_OUT");
    if (!path || !*path) return 0;

    keel_perf_counters_t snap;
    char json[1024];
#if defined(__linux__)
    uint64_t instructions;
    const bool measured = perf_pmu_stop(&instructions);
#endif
    keel_perf_counters_snapshot(&snap);
    const int length = keel_perf_counters_format_json(&snap, json, sizeof(json));
    if (length < 0 || (size_t)length >= sizeof(json)) return -1;

#if defined(__APPLE__) || defined(__linux__)
    keel_bench_native_snapshot_t native_snapshot;
    if (keel_bench_native_snapshot) keel_bench_native_snapshot(&native_snapshot);
#endif
    FILE* output = fopen(path, "w");
    if (!output) return -1;
    json[length - 1] = '\0';
    bool ok = fprintf(output, "{\"logical_counters\":%s", json) >= 0;
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_native_snapshot && keel_bench_native_dump)
        ok &= keel_bench_native_dump(output, &native_snapshot) >= 0;
#endif
    ok &= fputc('}', output) != EOF;
    ok &= perf_write_image(output);
#if defined(__linux__)
    if (measured) {
        ok &= fprintf(output, ",\"pmu\":{\"status\":\"ok\",\"instructions_retired\":%" PRIu64
                      ",\"scope\":\"main_thread_user_space\"}", instructions) >= 0;
    } else
#endif
    if (perf_pmu_reason) {
        ok &= fprintf(output, ",\"pmu\":{\"status\":\"unavailable\",\"reason\":\"%s\"}", perf_pmu_reason) >= 0;
    }
    ok &= fputs("}\n", output) >= 0;
    return fclose(output) == 0 && ok ? 0 : -1;
#endif
}

#if !defined(__wasm__)
static void perf_dump_at_exit(void) { (void)keel_perf_counters_dump_env(); }

void keel_perf_counters_start_from_env(void) {
    static bool started;
    const char* path = getenv("KEEL_BENCH_COUNTERS_OUT");
    if (started || !path || !*path || atexit(perf_dump_at_exit) != 0) return;
    started = true;
    keel_perf_counters_reset();
#if defined(__APPLE__) || defined(__linux__)
    if (keel_bench_native_start) keel_bench_native_start();
    if (keel_bench_profile_start) keel_bench_profile_start();
#endif
    const char* pmu = getenv("KEEL_BENCH_PMU");
    if (pmu && strcmp(pmu, "1") == 0) {
#if defined(__linux__)
        perf_pmu_start();
#else
        perf_pmu_reason = "thread hardware counters require Linux perf_event_open";
#endif
    }
}
#endif
#endif

KEEL_WASM_ABI keel_chunk_hdr_t* keel_chunk_from_ptr(const void* ptr) {
    return (keel_chunk_hdr_t*)((uintptr_t)ptr & KEEL_CHUNK_MASK);
}

static inline bool arena_size_valid(size_t size) {
    if (size > SIZE_MAX - KEEL_CHUNK_SIZE - ARENA_START) return false;
#if SIZE_MAX > INT64_MAX
    if (size > INT64_MAX - KEEL_CHUNK_SIZE) return false;
#endif
    return true;
}

static inline keel_managed_ref_t arena_bump(keel_chunk_mgr_stats_t* stats, keel_chunk_hdr_t* hdr,
                                           int64_t start, int64_t aligned, int64_t charge) {
    hdr->used_bytes = start + aligned;
    ++hdr->live_objects;
    stats->used_bytes += charge;
    ++stats->live_objects;
    return (keel_managed_ref_t){(uint8_t*)hdr + start, hdr->generation};
}

#if defined(KEEL_WASM_LEAN_MEM)
typedef struct {
    keel_chunk_mgr_t public;
    keel_chunk_hdr_t* current;
    keel_chunk_mgr_stats_t stats;
    uint32_t island_flags;
    size_t refs;
} arena_mgr_t;

static uint64_t next_generation = 1;

static keel_chunk_hdr_t* arena_add_chunk(arena_mgr_t* mgr, size_t pages) {
    keel_chunk_hdr_t* chunk = keel_wasm_acquire_pages(pages);
    if (!chunk) return NULL;
    *chunk = (keel_chunk_hdr_t){
        .mgr_id = mgr->public.mgr_id,
        .generation = mgr->public.generation,
        .used_bytes = ARENA_START,
        .island_flags = &mgr->island_flags,
        .next = mgr->public.chunk,
        .pages = pages,
    };
    mgr->public.chunk = chunk;
    return chunk;
}

KEEL_WASM_ABI keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    arena_mgr_t* mgr = calloc(1, sizeof(*mgr));
    if (!mgr) return NULL;
    uint64_t id = next_generation++;
    mgr->public = (keel_chunk_mgr_t){
        .mgr_id = id, .generation = id,
        .budget_bytes = budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE,
    };
    mgr->current = arena_add_chunk(mgr, 1);
    if (!mgr->current) {
        free(mgr);
        return NULL;
    }
    mgr->stats.used_bytes = ARENA_START;
    mgr->refs = 1;
    return &mgr->public;
}

static void arena_drop_ref(arena_mgr_t* mgr) {
    if (--mgr->refs == 0) free(mgr);
}

KEEL_WASM_ABI void keel_chunk_mgr_destroy(keel_chunk_mgr_t* public) {
    if (!public) return;
    arena_mgr_t* mgr = (arena_mgr_t*)public;
    while (public->chunk) {
        keel_chunk_hdr_t* chunk = public->chunk;
        public->chunk = chunk->next;
        if (chunk->origin) arena_drop_ref((arena_mgr_t*)chunk->origin);
        keel_wasm_release_pages(chunk, chunk->pages);
    }
    mgr->current = NULL;
    mgr->stats = (keel_chunk_mgr_stats_t){0};
}

KEEL_WASM_ABI void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr) {
    if (!mgr) return;
    keel_chunk_mgr_destroy(mgr);
    arena_drop_ref((arena_mgr_t*)mgr);
}

KEEL_WASM_ABI keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr) {
    return mgr ? ((const arena_mgr_t*)mgr)->stats : (keel_chunk_mgr_stats_t){0};
}

static keel_managed_ref_t alloc_from_arena(keel_chunk_mgr_t* public, size_t size, size_t alignment) {
    const keel_managed_ref_t empty = {NULL, 0};
    if (!public || !arena_size_valid(size)) return empty;
    arena_mgr_t* mgr = (arena_mgr_t*)public;
    keel_chunk_hdr_t* chunk = mgr->current;
    if (!chunk || (mgr->island_flags & KEEL_CHUNK_FROZEN)) return empty;
    size_t start = ALIGN_TO((size_t)chunk->used_bytes, alignment);
    size_t aligned = ALIGN_TO(size ? size : 1, alignment);
    bool oversized = size > ARENA_LARGE_THRESHOLD;
    bool grow = oversized || start + aligned > KEEL_CHUNK_SIZE;
    int64_t charge = (int64_t)(aligned + (grow ? ARENA_START : start - (size_t)chunk->used_bytes));
    if (charge > public->budget_bytes - mgr->stats.used_bytes) return empty;
    if (grow) {
        size_t pages = ALIGN_TO(aligned + ARENA_START, KEEL_CHUNK_SIZE) / KEEL_CHUNK_SIZE;
        chunk = arena_add_chunk(mgr, pages);
        if (!chunk) return empty;
        if (!oversized) mgr->current = chunk;
        start = ARENA_START;
    }
    return arena_bump(&mgr->stats, chunk, (int64_t)start, (int64_t)aligned, charge);
}

bool keel_mem_arena_owns(const keel_chunk_mgr_t* mgr, const void* ptr) {
    for (const keel_chunk_hdr_t* chunk = mgr->chunk; chunk; chunk = chunk->next) {
        if (keel_mem_arena_contains(chunk, ptr)) return true;
    }
    return false;
}

void keel_mem_arena_set_frozen(keel_chunk_mgr_t* mgr, bool frozen) {
    ((arena_mgr_t*)mgr)->island_flags = frozen ? KEEL_CHUNK_FROZEN : 0;
}

void keel_mem_arena_adopt(keel_chunk_mgr_t* parent, keel_chunk_mgr_t* child) {
    arena_mgr_t* dst = (arena_mgr_t*)parent;
    arena_mgr_t* src = (arena_mgr_t*)child;
    keel_chunk_hdr_t** link = &child->chunk;
    for (; *link; link = &(*link)->next) {
        keel_chunk_hdr_t* chunk = *link;
        chunk->mgr_id = parent->mgr_id;
        chunk->island_flags = &dst->island_flags;
        /* Existing German values still carry their original arena pointer. */
        if (!chunk->origin) {
            chunk->origin = child;
            ++src->refs;
        }
    }
    *link = parent->chunk;
    parent->chunk = child->chunk;
    dst->current = src->current;
    dst->stats.used_bytes += src->stats.used_bytes;
    dst->stats.live_objects += src->stats.live_objects;
    child->chunk = NULL;
    keel_chunk_mgr_dispose(child);
}
#else
#if defined(KEEL_NATIVE_ARENA_OBS)
#include "rt_atomic.h"

#if defined(_MSC_VER)
#define ARENA_NOINLINE __declspec(noinline)
#else
#define ARENA_NOINLINE __attribute__((noinline))
#endif

typedef struct {
    keel_chunk_hdr_t header;
    keel_chunk_birth_t birth;
} arena_chunk_header_t;

static _Atomic(keel_mem_obs_mode_t) arena_obs_mode;
static _Atomic(uint64_t) arena_pc_stacks[KEEL_MEM_PC_SLOTS][KEEL_MEM_PC_DEPTH];

_Static_assert(sizeof(keel_chunk_birth_t) == 16, "arena birth certificate must be 16 bytes");
_Static_assert(sizeof(arena_chunk_header_t) <= ARENA_START, "arena birth must fit the header padding");
_Static_assert(ARENA_START + ARENA_ALIGNMENT - 1 + KEEL_MEM_MAX_START_OFFSET <= UINT16_MAX,
               "arena payload start must fit its header field");
_Static_assert((KEEL_MEM_PC_SLOTS & (KEEL_MEM_PC_SLOTS - 1)) == 0, "PC slots must be a power of two");
_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(uint64_t, ATOMIC_LONG_LOCK_FREE) &&
               KEEL_ATOMIC_ALWAYS_LOCK_FREE(uint64_t, ATOMIC_LLONG_LOCK_FREE),
               "PC words must be lock-free");
/* Count the certificate, payload start and both cursors per chunk, even when they fit
 * existing padding. The table has no per-entry allocation or overflow list. */
_Static_assert(sizeof(arena_obs_mode) + sizeof(arena_pc_stacks) +
               (sizeof(keel_chunk_birth_t) + sizeof(uint16_t) + 2 * sizeof(uint32_t)) *
               ((1ULL << 30) / KEEL_CHUNK_SIZE) <= 512 * 1024, "arena observation metadata budget");

void keel_mem_set_obs_mode(keel_mem_obs_mode_t mode) {
    keel_rt_atomic_store(&arena_obs_mode, mode, memory_order_relaxed);
}

static uint64_t arena_mix(uint64_t value) {
    value = (value ^ (value >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    value = (value ^ (value >> 27)) * UINT64_C(0x94d049bb133111eb);
    return value ^ (value >> 31);
}

uint32_t keel_mem_pc_intern(const uint64_t pcs[KEEL_MEM_PC_DEPTH]) {
    if (!pcs[0]) return 0;
    uint64_t hash = 0;
    for (unsigned i = 0; i < KEEL_MEM_PC_DEPTH; ++i) {
        if (pcs[i] == UINT64_MAX) return KEEL_MEM_PC_OVERFLOW;
        hash = arena_mix(hash ^ pcs[i]);
    }

    const unsigned mask = KEEL_MEM_PC_SLOTS - 1;
    unsigned slot = (unsigned)hash & mask;
    for (unsigned probe = 0; probe < KEEL_MEM_PC_SLOTS; ++probe, slot = (slot + 1) & mask) {
        unsigned i = 0;
        /* Publish immutable PCs in order. A contender can finish a matching
         * prefix itself. Every skipped slot has a permanent mismatch, so
         * a stalled writer cannot block progress or split the overflow ID. */
        for (; i < KEEL_MEM_PC_DEPTH; ++i) {
            uint64_t pc = pcs[i] ? pcs[i] : UINT64_MAX;
            _Atomic(uint64_t)* word = &arena_pc_stacks[slot][i];
            uint64_t seen = keel_rt_atomic_load(word, memory_order_acquire);
            if (!seen && keel_rt_atomic_cas(word, &seen, pc, memory_order_acq_rel, memory_order_acquire))
                continue;
            if (seen != pc) break;
        }
        if (i == KEEL_MEM_PC_DEPTH) return slot + 1;
    }
    return KEEL_MEM_PC_OVERFLOW;
}

bool keel_mem_pc_lookup(uint32_t id, uint64_t out[KEEL_MEM_PC_DEPTH]) {
    if (id == 0 || id > KEEL_MEM_PC_SLOTS) return false;
    _Atomic(uint64_t)* slot = arena_pc_stacks[id - 1];
    /* The last PC publishes all earlier words, including words installed
     * by other writers that helped complete this slot. */
    uint64_t last = keel_rt_atomic_load(&slot[KEEL_MEM_PC_DEPTH - 1], memory_order_acquire);
    if (!last) return false;
    for (unsigned i = 0; i < KEEL_MEM_PC_DEPTH - 1; ++i) {
        uint64_t pc = keel_rt_atomic_load(&slot[i], memory_order_relaxed);
        out[i] = pc == UINT64_MAX ? 0 : pc;
    }
    out[KEEL_MEM_PC_DEPTH - 1] = last == UINT64_MAX ? 0 : last;
    return true;
}
#else
#define ARENA_NOINLINE
#endif

#if defined(__wasm__)
#define KEEL_THREAD_LOCAL KEEL_WASM_TLS
#elif !defined(_WIN32)
#include <sys/mman.h>
#endif

#if !defined(__wasm__)
static void* keel_allocate_chunk_pages(size_t size) {
#if defined(_WIN32)
    /* Reservations are aligned to the Windows allocation granularity (64 KiB).
     * Avoid committing a second chunk's worth of heap alignment padding. */
    _Static_assert(KEEL_CHUNK_SIZE == 65536, "Windows chunk alignment");
    return VirtualAlloc(NULL, size, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
#else
    return aligned_alloc(KEEL_CHUNK_SIZE, size);
#endif
}

static void keel_release_chunk_pages(void* ptr) {
#if defined(_WIN32)
    VirtualFree(ptr, 0, MEM_RELEASE);
#else
    free(ptr);
#endif
}
#endif

#define CHUNK_BUCKETS 1024
static chunk_record_t* chunk_index[CHUNK_BUCKETS];
keel_chunk_pool_t keel_mem_global_chunks;
chunk_chain_t keel_mem_cached_arena_chunks;

static KEEL_RT_ATOMIC(int) sanitize_mem;

void keel_mem_set_sanitize(bool enabled) {
    keel_rt_atomic_store(&sanitize_mem, enabled ? 2 : 1, memory_order_relaxed);
}

bool keel_mem_sanitize_enabled(void) {
    int state = keel_rt_atomic_load(&sanitize_mem, memory_order_relaxed);
#if !defined(__wasm__)
    if (!state) {
        const char* value = getenv("KEEL_SANITIZE_MEM");
        int initial = value && *value && strcmp(value, "0") != 0 ? 2 : 1;
        if (keel_rt_atomic_cas(&sanitize_mem, &state, initial,
                                                    memory_order_relaxed, memory_order_relaxed)) {
            state = initial;
        }
    }
#endif
    return state == 2;
}

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
static KEEL_RT_ATOMIC(int) sanitize_quarantine;
static bool keel_mem_quarantine_enabled(void) {
    int state = keel_rt_atomic_load(&sanitize_quarantine, memory_order_relaxed);
    if (!state) {
        const char* value = getenv("KEEL_SANITIZE_QUARANTINE");
        state = value && strcmp(value, "1") == 0 ? 2 : 1;
        keel_rt_atomic_store(&sanitize_quarantine, state, memory_order_relaxed);
    }
    return state == 2;
}

#define KEEL_CHUNK_QUARANTINE_CAP 8u
static void* quarantined_chunks[KEEL_CHUNK_QUARANTINE_CAP];
static unsigned quarantine_next;

static bool protect_quarantined_chunk(void* base, bool protect) {
#if defined(_WIN32)
    DWORD old;
    return VirtualProtect(base, KEEL_CHUNK_SIZE, protect ? PAGE_NOACCESS : PAGE_READWRITE, &old) != 0;
#else
    return mprotect(base, KEEL_CHUNK_SIZE, protect ? PROT_NONE : PROT_READ | PROT_WRITE) == 0;
#endif
}

/* Called under chunk_gate. Remove metadata before protecting the old payload. */
static void quarantine_chunk(chunk_record_t* entry) {
    void* base = entry->base;
    keel_mem_detach_chunk(entry);
    if (!protect_quarantined_chunk(base, true)) {
        keel_release_chunk_pages(base);
        return;
    }
    void* evicted = quarantined_chunks[quarantine_next];
    if (evicted) {
        if (!protect_quarantined_chunk(evicted, false)) abort();
        keel_release_chunk_pages(evicted);
    }
    quarantined_chunks[quarantine_next] = base;
    quarantine_next = (quarantine_next + 1) % KEEL_CHUNK_QUARANTINE_CAP;
}

static bool try_quarantine_chunk(chunk_record_t* entry, bool poisoned) {
    if (!poisoned || !keel_mem_quarantine_enabled()) return false;
    quarantine_chunk(entry);
    return true;
}
#endif

static KEEL_RT_ATOMIC(uint64_t) next_generation = 1;

uint64_t keel_mem_next_id(void) {
    return keel_rt_atomic_add(&next_generation, 1, memory_order_relaxed);
}

static KEEL_RT_ATOMIC(uint64_t) next_owner_id = 1;
static KEEL_THREAD_LOCAL uint64_t owner_id;
#if !defined(_WIN32) && (!defined(__wasm__) || !defined(__wasm_atomics__))
static KEEL_THREAD_LOCAL arena_cache_t* local_cache;
#endif
arena_cache_t* keel_mem_arena_caches;

/* The gate protects the address index, pools, and shared reference counts.
 * Live arena metadata requires exclusive admission through the lease state.
 * Borrow guards hold no gate while client code uses the object. */
#if defined(__wasm__)
static keel_wasm_lock_t chunk_gate;
void keel_mem_lock_chunks(void) { keel_wasm_lock(&chunk_gate); }
void keel_mem_unlock_chunks(void) { keel_wasm_unlock(&chunk_gate); }
#else
#if defined(_WIN32)
static keel_os_mutex_t chunk_gate;
static INIT_ONCE chunk_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK chunk_gate_init(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    return keel_os_mutex_init(&chunk_gate);
}

void keel_mem_lock_chunks(void) {
    if (!InitOnceExecuteOnce(&chunk_once, chunk_gate_init, NULL, NULL)) abort();
    keel_os_mutex_lock(&chunk_gate);
}
#else
static keel_os_mutex_t chunk_gate = PTHREAD_MUTEX_INITIALIZER;

void keel_mem_lock_chunks(void) { keel_os_mutex_lock(&chunk_gate); }
#endif

void keel_mem_unlock_chunks(void) { keel_os_mutex_unlock(&chunk_gate); }
#endif

static void chain_append(chunk_chain_t* chain, chunk_record_t* entry) {
    entry->arena_prev = chain->last;
    entry->arena_next = NULL;
    if (chain->last) chain->last->arena_next = entry;
    else chain->first = entry;
    chain->last = entry;
    ++chain->count;
}

static void chain_remove(chunk_chain_t* chain, chunk_record_t* entry) {
    if (entry->arena_prev) entry->arena_prev->arena_next = entry->arena_next;
    else chain->first = entry->arena_next;
    if (entry->arena_next) entry->arena_next->arena_prev = entry->arena_prev;
    else chain->last = entry->arena_prev;
    entry->arena_next = entry->arena_prev = NULL;
    --chain->count;
}

void keel_mem_chain_splice(chunk_chain_t* dst, chunk_chain_t* src) {
    if (!src->first) return;
    src->first->arena_prev = dst->last;
    if (dst->last) dst->last->arena_next = src->first;
    else dst->first = src->first;
    dst->last = src->last;
    dst->count += src->count;
    *src = (chunk_chain_t){0};
}

void keel_mem_release_arena_lease(arena_lease_t* lease) {
    if (--lease->refs == 0) free((char*)lease - offsetof(arena_mgr_t, lease));
}

static void detach_arena(chunk_record_t* entry) {
    if (!entry->arena) return;
    keel_rt_atomic_store(&entry->binding, 0, memory_order_relaxed);
    if (entry->origin) {
        keel_mem_release_arena_lease(entry->origin);
        entry->origin = NULL;
    }
    ((keel_chunk_hdr_t*)entry->base)->island_flags = NULL;
    keel_mem_release_arena_lease(entry->arena);
    entry->arena = NULL;
}

static size_t chunk_bucket(const void* base) {
    return ((uintptr_t)base / KEEL_CHUNK_SIZE) % CHUNK_BUCKETS;
}

chunk_record_t* keel_mem_find_chunk(const void* base) {
    for (chunk_record_t* entry = chunk_index[chunk_bucket(base)]; entry; entry = entry->hash_next) {
        if (entry->base == base) return entry;
    }
    return NULL;
}

void keel_mem_detach_chunk(chunk_record_t* entry) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_release(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
    *entry->hash_link = entry->hash_next;
    if (entry->hash_next) entry->hash_next->hash_link = entry->hash_link;
    *entry->pool_link = entry->pool_next;
    if (entry->pool_next) entry->pool_next->pool_link = entry->pool_link;
    detach_arena(entry);
    free(entry->legacy_borrows);
    free(entry);
}

void keel_mem_delete_chunk(chunk_record_t* entry) {
    void* base = entry->base;
#if defined(__wasm__)
    size_t pages = entry->pages;
#endif
    keel_mem_detach_chunk(entry);
#if defined(__wasm__)
    keel_wasm_release_pages(base, pages);
#else
    keel_release_chunk_pages(base);
#endif
}

static chunk_record_t* allocate_chunk(keel_chunk_pool_t* pool, size_t size) {
    chunk_record_t* entry = calloc(1, sizeof(*entry));
    if (!entry) return NULL;
    keel_rt_atomic_init(&entry->binding, 0);
#if defined(__wasm__)
    entry->pages = size / KEEL_CHUNK_SIZE;
    entry->base = keel_wasm_acquire_pages(entry->pages);
#else
    entry->base = keel_allocate_chunk_pages(size);
#endif
    if (!entry->base) {
        free(entry);
        return NULL;
    }
    entry->pool = pool;
    entry->pool_link = &pool->owned_chunks;
    entry->pool_next = pool->owned_chunks;
    if (entry->pool_next) entry->pool_next->pool_link = &entry->pool_next;
    pool->owned_chunks = entry;
    size_t bucket = chunk_bucket(entry->base);
    entry->hash_next = chunk_index[bucket];
    entry->hash_link = &chunk_index[bucket];
    if (entry->hash_next) entry->hash_next->hash_link = &entry->hash_next;
    chunk_index[bucket] = entry;
    return entry;
}

void keel_mem_delete_first_chunk(chunk_chain_t* chain) {
    chunk_record_t* entry = chain->first;
    if (entry) {
        chain_remove(chain, entry);
        keel_mem_delete_chunk(entry);
    }
}

static bool advise_chunk_reclaim(void* base) {
#if defined(__wasm__)
    (void)base;
    return false;
#elif defined(MADV_FREE)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_FREE) == 0;
#elif defined(MADV_DONTNEED)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_DONTNEED) == 0;
#else
    (void)base;
    return false;
#endif
}

static void reclaim_arena_cache_overflow(void) {
    while (keel_mem_cached_arena_chunks.count > KEEL_CHUNK_POOL_CAP) {
        keel_mem_delete_first_chunk(&keel_mem_cached_arena_chunks);
    }
}

#if defined(__wasm__)
#if !defined(__wasm_atomics__)
arena_cache_t* keel_mem_current_cache(void) { return local_cache; }
static bool init_cache_key(void) { return true; }
static bool set_cache(arena_cache_t* cache) {
    local_cache = cache;
    return true;
}
#else
/* Without OS thread-exit hooks, use the shared pool for threaded WASM. */
arena_cache_t* keel_mem_current_cache(void) { return NULL; }
static bool init_cache_key(void) { return false; }
static bool set_cache(arena_cache_t* cache) { (void)cache; return false; }
#endif
#else
static void destroy_thread_cache(arena_cache_t* cache) {
#if !defined(_WIN32)
    local_cache = NULL;
#endif
    keel_mem_lock_chunks();
    arena_cache_t** link = &keel_mem_arena_caches;
    while (*link != cache) link = &(*link)->next;
    *link = cache->next;
    unsigned count = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
    keel_mem_global_chunks.checked_out -= count;
    keel_mem_global_chunks.total_reused += keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
    for (unsigned i = 0; i < count; ++i) keel_mem_delete_chunk(cache->chunks[i]);
    keel_mem_unlock_chunks();
    for (unsigned i = 0; i < cache->manager_count; ++i) free(cache->managers[i]);
    free(cache);
}

static void drain_arena_cache(void);

#if defined(_WIN32)
static INIT_ONCE cache_once = INIT_ONCE_STATIC_INIT;
static DWORD cache_key;
static void CALLBACK exit_thread_cache(void* arg) {
    /* DeleteFiber can invoke this callback on behalf of a different fiber. */
    if (FlsGetValue(cache_key) == arg) FlsSetValue(cache_key, NULL);
    destroy_thread_cache(arg);
}
static BOOL CALLBACK create_cache_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    cache_key = FlsAlloc(exit_thread_cache);
    if (cache_key == FLS_OUT_OF_INDEXES) return FALSE;
    atexit(drain_arena_cache);
    return TRUE;
}
static bool init_cache_key(void) {
    return InitOnceExecuteOnce(&cache_once, create_cache_key, NULL, NULL) != 0;
}
/* FLS keeps the cleanup callback attached to the fiber that owns this cache. */
arena_cache_t* keel_mem_current_cache(void) {
    return init_cache_key() ? FlsGetValue(cache_key) : NULL;
}
static bool set_cache(arena_cache_t* cache) { return FlsSetValue(cache_key, cache) != 0; }
#else
static pthread_once_t cache_once = PTHREAD_ONCE_INIT;
static pthread_key_t cache_key;
static bool cache_key_ready;
static void exit_thread_cache(void* arg) { destroy_thread_cache(arg); }
static void create_cache_key(void) {
    cache_key_ready = pthread_key_create(&cache_key, exit_thread_cache) == 0;
    atexit(drain_arena_cache);
}
static bool init_cache_key(void) {
    return pthread_once(&cache_once, create_cache_key) == 0 && cache_key_ready;
}
arena_cache_t* keel_mem_current_cache(void) { return local_cache; }
static bool set_cache(arena_cache_t* cache) {
    if (pthread_setspecific(cache_key, cache) != 0) return false;
    local_cache = cache;
    return true;
}
#endif

static void drain_arena_cache(void) {
    arena_cache_t* cache = keel_mem_current_cache();
    if (cache && set_cache(NULL)) destroy_thread_cache(cache);
    keel_mem_lock_chunks();
    while (keel_mem_cached_arena_chunks.first) keel_mem_delete_first_chunk(&keel_mem_cached_arena_chunks);
    keel_mem_unlock_chunks();
}
#endif

static arena_cache_t* thread_cache(void) {
    arena_cache_t* cache = keel_mem_current_cache();
    if (cache || !init_cache_key()) return cache;
    cache = calloc(1, sizeof(*cache));
    if (!cache) return NULL;
    keel_rt_atomic_init(&cache->chunk_count, 0);
    keel_rt_atomic_init(&cache->reused, 0);
    if (!set_cache(cache)) { free(cache); return NULL; }
    keel_mem_lock_chunks();
    cache->next = keel_mem_arena_caches;
    keel_mem_arena_caches = cache;
    keel_mem_unlock_chunks();
    return cache;
}

static chunk_record_t* take_cached_chunk(arena_cache_t* cache) {
    if (!cache) return NULL;
    unsigned count = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
    if (!count) return NULL;
    keel_rt_atomic_store(&cache->chunk_count, count - 1, memory_order_relaxed);
    uint64_t reused = keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
    keel_rt_atomic_store(&cache->reused, reused + 1, memory_order_relaxed);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_chunk_acquires, 1);
    keel_alloc_track_domain_record(cache->chunks[count - 1]->base, KEEL_ALLOC_TRACK_CHUNK, KEEL_CHUNK_SIZE);
#endif
    return cache->chunks[count - 1];
}

static uint64_t new_arena_id(arena_cache_t* cache) {
    if (!cache) return keel_mem_next_id();
    if (!cache->ids_left) {
        cache->next_id = keel_rt_atomic_add(&next_generation, ARENA_ID_BATCH,
                                                   memory_order_relaxed);
        cache->ids_left = ARENA_ID_BATCH;
    }
    --cache->ids_left;
    return cache->next_id++;
}

chunk_record_t* keel_mem_acquire_chunk(keel_chunk_pool_t* pool) {
    if (pool->closed) return NULL;
    chunk_record_t* entry;
    if (pool == &keel_mem_global_chunks && keel_mem_cached_arena_chunks.first) {
        entry = keel_mem_cached_arena_chunks.last;
        chain_remove(&keel_mem_cached_arena_chunks, entry);
        detach_arena(entry);
        ++pool->total_reused;
    } else if (pool->free_count) {
        entry = keel_mem_find_chunk(pool->free_chunks[--pool->free_count]);
        pool->free_chunks[pool->free_count] = NULL;
        ++pool->total_reused;
    } else {
        entry = allocate_chunk(pool, KEEL_CHUNK_SIZE);
        if (!entry) return NULL;
        ++pool->total_allocated;
    }
    entry->kind = CHUNK_RAW;
    entry->state = CHUNK_LEASED;
    ++pool->checked_out;
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_chunk_acquires, 1);
    keel_alloc_track_domain_record(entry->base, KEEL_ALLOC_TRACK_CHUNK, KEEL_CHUNK_SIZE);
#endif
    return entry;
}

void keel_mem_release_chunk(chunk_record_t* entry, bool advise_reclaim) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_release(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
    keel_chunk_pool_t* pool = entry->pool;
    --pool->checked_out;
    if (entry->state == CHUNK_FROZEN) {
        entry->state = CHUNK_FROZEN_RETURNED;
        return;
    }
    if (keel_mem_sanitize_enabled()) {
        memset(entry->base, KEEL_MEM_POISON_BYTE, KEEL_CHUNK_SIZE);
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
        if (keel_mem_quarantine_enabled()) {
            quarantine_chunk(entry);
            return;
        }
#endif
    }
    if (pool->closed || pool->free_count == KEEL_CHUNK_POOL_CAP) {
        keel_mem_delete_chunk(entry);
        return;
    }
    if ((advise_reclaim || pool->free_count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK) &&
        advise_chunk_reclaim(entry->base)) ++pool->lazy_reclaims;
    entry->kind = CHUNK_RAW;
    entry->state = CHUNK_CACHED;
    pool->free_chunks[pool->free_count++] = entry->base;
}

bool keel_mem_is_arena_chunk(const chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA || entry->kind == CHUNK_ARENA_LARGE;
}

static chunk_chain_t* arena_chain(chunk_record_t* entry) {
    return entry->kind == CHUNK_ARENA ? &entry->arena->available : &entry->arena->oversized;
}

/* A caller holding admission must release it before taking chunk_gate. */
enum arena_state keel_mem_admit_arena(arena_lease_t* lease) {
    int state = keel_rt_atomic_load(&lease->state, memory_order_acquire);
    for (;;) {
        if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
            state = keel_rt_atomic_load(&lease->state, memory_order_acquire);
            continue;
        }
        int busy;
        if (state == ARENA_PRIVATE) busy = ARENA_PRIVATE_BUSY;
        else if (state == ARENA_SHARED) busy = ARENA_SHARED_BUSY;
        else return state;
        if (keel_rt_atomic_cas(&lease->state, &state, busy,
                                                    memory_order_acquire, memory_order_acquire)) {
            return busy;
        }
    }
}

void keel_mem_publish_arena(arena_lease_t* lease, enum arena_state state) {
    keel_rt_atomic_store(&lease->state, state, memory_order_release);
}

void keel_mem_leave_arena(arena_lease_t* lease, enum arena_state state) {
    if (state == ARENA_PRIVATE_BUSY) keel_mem_publish_arena(lease, ARENA_PRIVATE);
    if (state == ARENA_SHARED_BUSY) keel_mem_publish_arena(lease, ARENA_SHARED);
}

/* Chunks are indexed before binding. Exclusive admission publishes the
 * transition and gives each indexed chunk one lease reference. */
static enum arena_state share_arena(arena_lease_t* lease) {
    lease->refs += lease->available.count + lease->oversized.count;
    keel_mem_publish_arena(lease, ARENA_SHARED_BUSY);
    return ARENA_SHARED_BUSY;
}

static enum arena_state admit_manager(arena_mgr_t* mgr) {
    enum arena_state state = keel_mem_admit_arena(&mgr->lease);
    if (state == ARENA_PRIVATE_BUSY && mgr->owner_id != owner_id) return share_arena(&mgr->lease);
    return state;
}

static chunk_record_t* acquire_arena_chunk(enum chunk_kind kind, size_t size) {
    chunk_record_t* entry;
    if (kind == CHUNK_ARENA) {
        entry = keel_mem_acquire_chunk(&keel_mem_global_chunks);
    } else {
        entry = allocate_chunk(&keel_mem_global_chunks, size);
        if (entry) {
            ++keel_mem_global_chunks.checked_out;
#if !defined(KEEL_WASM_MINIMAL)
            keel_perf_count(KEEL_PERF_chunk_acquires, 1);
            keel_alloc_track_domain_record(entry->base, KEEL_ALLOC_TRACK_CHUNK, size);
#endif
        }
    }
    if (entry) entry->kind = kind;
    return entry;
}

#if defined(KEEL_NATIVE_ARENA_OBS)
static void arena_set_logical_end(chunk_record_t* entry, uint32_t end) {
    entry->logical_end = end;
    entry->bump_limit = end < KEEL_CHUNK_SIZE ? end : KEEL_CHUNK_SIZE;
}
#endif

static void bind_arena_chunk(arena_mgr_t* mgr, chunk_record_t* entry, bool shared) {
    keel_chunk_hdr_t* hdr = entry->base;
    hdr->mgr_id = mgr->public.mgr_id;
    hdr->generation = mgr->public.generation;
    hdr->used_bytes = ARENA_START;
    hdr->live_objects = 0;
    hdr->active_borrows = 0;
    hdr->destroyed = false;
    hdr->island_flags = mgr->modal ? &mgr->island_flags : NULL;
#if defined(KEEL_NATIVE_ARENA_OBS)
    hdr->arena_first_offset = ARENA_START;
    ((arena_chunk_header_t*)hdr)->birth = (keel_chunk_birth_t){0};
    arena_set_logical_end(entry, KEEL_CHUNK_SIZE);
#endif
    if (shared) ++mgr->lease.refs;
    entry->arena = &mgr->lease;
    chain_append(arena_chain(entry), entry);
    if (entry->kind == CHUNK_ARENA) mgr->current = entry;
    keel_rt_atomic_store(&entry->binding, ARENA_BOUND, memory_order_release);
}

keel_chunk_mgr_t* keel_mem_create_chunk_mgr(int64_t budget_bytes, bool modal) {
    arena_cache_t* cache = thread_cache();
    arena_mgr_t* mgr;
    if (cache && cache->manager_count) {
        mgr = cache->managers[--cache->manager_count];
        keel_mem_publish_arena(&mgr->lease, ARENA_PRIVATE_BUSY);
    } else {
        mgr = malloc(sizeof(*mgr));
        if (!mgr) return NULL;
        keel_rt_atomic_init(&mgr->lease.state, ARENA_PRIVATE_BUSY);
    }
    chunk_record_t* entry = take_cached_chunk(cache);
    if (!entry) {
        keel_mem_lock_chunks();
        entry = acquire_arena_chunk(CHUNK_ARENA, KEEL_CHUNK_SIZE);
        keel_mem_unlock_chunks();
        if (!entry) { free(mgr); return NULL; }
    }
    if (!owner_id) owner_id = keel_rt_atomic_add(&next_owner_id, 1, memory_order_relaxed);
    mgr->owner_id = owner_id;
    mgr->modal = modal;
    mgr->island_flags = 0;
    uint64_t id = new_arena_id(cache);
    mgr->public = (keel_chunk_mgr_t){entry->base, id, id,
                                    budget_bytes > 0 ? budget_bytes : (int64_t)KEEL_CHUNK_SIZE};
    mgr->lease.available = (chunk_chain_t){0};
    mgr->lease.oversized = (chunk_chain_t){0};
    mgr->lease.stats = (keel_chunk_mgr_stats_t){.used_bytes = ARENA_START};
    mgr->lease.refs = 1;
    bind_arena_chunk(mgr, entry, modal);
    keel_mem_publish_arena(&mgr->lease, modal ? ARENA_SHARED : ARENA_PRIVATE);
    return &mgr->public;
}

KEEL_WASM_ABI keel_chunk_mgr_t* keel_chunk_mgr_create(int64_t budget_bytes) {
    return keel_mem_create_chunk_mgr(budget_bytes, false);
}

#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
/* A negative threshold is uninitialized. Zero caches disabled telemetry. */
static KEEL_RT_ATOMIC(int64_t) arena_warn_bytes = -1;

static int64_t parse_arena_warn_bytes(void) {
    const char* value = getenv("KOVA_ARENA_WARN_BYTES");
    if (!value) value = getenv("KEEL_ARENA_WARN_BYTES");
    if (!value || *value < '0' || *value > '9') return 0;
    char* end;
    const unsigned long long budget = strtoull(value, &end, 10);
    return *end || budget > INT64_MAX ? 0 : (int64_t)budget;
}
#endif

static void warn_arena_high_watermark(const arena_mgr_t* mgr) {
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
    int64_t budget = keel_rt_atomic_load(&arena_warn_bytes, memory_order_relaxed);
    if (budget < 0) {
        const int64_t initial = parse_arena_warn_bytes();
        if (keel_rt_atomic_cas(&arena_warn_bytes, &budget, initial,
                              memory_order_relaxed, memory_order_relaxed)) {
            budget = initial;
        }
    }
    if (!budget || mgr->lease.stats.used_bytes < budget) return;
    fprintf(stderr, "kova arena high-watermark: peak used_bytes=%" PRId64
            " budget=%" PRId64 " arena_budget=%" PRId64 "\n",
            mgr->lease.stats.used_bytes, budget, mgr->public.budget_bytes);
#else
    (void)mgr;
#endif
}

static void poison_arena_chunk(const chunk_record_t* entry) {
    keel_chunk_hdr_t* hdr = entry->base;
    memset((unsigned char*)hdr + ARENA_START, KEEL_MEM_POISON_BYTE,
           (size_t)hdr->used_bytes - ARENA_START);
    hdr->destroyed = true;
    hdr->live_objects = 0;
}

static void poison_arena_chain(const chunk_chain_t* chain) {
    for (chunk_record_t* entry = chain->first; entry; entry = entry->arena_next) {
        poison_arena_chunk(entry);
    }
}

static void clear_arena_handle(arena_mgr_t* mgr) {
    mgr->public.chunk->destroyed = true;
    mgr->public.chunk->live_objects = 0;
    mgr->public.chunk = NULL;
    mgr->current = NULL;
}

static void retire_cached(arena_mgr_t* mgr, arena_cache_t* cache, unsigned cached) {
    arena_lease_t* lease = &mgr->lease;
    warn_arena_high_watermark(mgr);
    bool pinned = false;
    for (chunk_record_t* entry = lease->available.first; entry; entry = entry->arena_next) {
        unsigned old = keel_rt_atomic_and(&entry->binding, ~ARENA_BOUND, memory_order_acq_rel);
        pinned |= (old & ARENA_PINNED) != 0;
    }
    if (keel_mem_sanitize_enabled()) poison_arena_chain(&lease->available);
    clear_arena_handle(mgr);
    lease->refs = 1;
    keel_mem_publish_arena(lease, ARENA_RETIRED_CACHED);
    if (pinned) {
        /* The lookup holds the gate until it drops its pin. Publish retirement
         * first so a lookup waiting for admission cannot deadlock with us. */
        keel_mem_lock_chunks();
        keel_mem_unlock_chunks();
    }
    for (chunk_record_t* entry = lease->available.first; entry; entry = entry->arena_next) {
        entry->arena = NULL;
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_release(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
        cache->chunks[cached++] = entry;
    }
    keel_rt_atomic_store(&cache->chunk_count, cached, memory_order_relaxed);
}

static void retire_shared(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    warn_arena_high_watermark(mgr);
    bool poison = keel_mem_sanitize_enabled();
    if (poison) {
        poison_arena_chain(&lease->available);
        poison_arena_chain(&lease->oversized);
    }
    clear_arena_handle(mgr);
    keel_mem_publish_arena(lease, ARENA_RETIRED_SHARED);
    keel_mem_global_chunks.checked_out -= lease->available.count + lease->oversized.count;
    while (lease->available.first) {
        chunk_record_t* entry = lease->available.first;
        chain_remove(&lease->available, entry);
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_release(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
        if (try_quarantine_chunk(entry, poison)) continue;
#endif
        if (keel_mem_cached_arena_chunks.count >= KEEL_CHUNK_POOL_CAP) {
            keel_mem_delete_chunk(entry);
            continue;
        }
        /* Sanitized islands retain their poison while the chunk is cached. */
        if (!(mgr->modal && poison) && keel_mem_cached_arena_chunks.count >= KEEL_CHUNK_POOL_RECLAIM_WATERMARK &&
            advise_chunk_reclaim(entry->base)) ++keel_mem_global_chunks.lazy_reclaims;
        chain_append(&keel_mem_cached_arena_chunks, entry);
    }
    while (lease->oversized.first) keel_mem_delete_first_chunk(&lease->oversized);
}

static bool try_retire_cached(arena_mgr_t* mgr) {
    arena_lease_t* lease = &mgr->lease;
    enum arena_state state = admit_manager(mgr);
    if (state != ARENA_PRIVATE_BUSY && state != ARENA_SHARED_BUSY) return state == ARENA_RETIRED_CACHED;
    arena_cache_t* cache = keel_mem_current_cache();
    if (!mgr->modal && cache && !lease->oversized.count && !lease->stats.active_borrows
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
        && !(keel_mem_sanitize_enabled() && keel_mem_quarantine_enabled())
#endif
    ) {
        unsigned cached = keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
        if (cached <= ARENA_CACHE_HOT_CHUNKS &&
            lease->available.count <= ARENA_CACHE_HOT_CHUNKS - cached) {
            retire_cached(mgr, cache, cached);
            return true;
        }
    }
    keel_mem_leave_arena(lease, state);
    return false;
}

static void finish_arena(keel_chunk_mgr_t* mgr, bool dispose) {
    if (!mgr) return;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    if (!impl->modal && try_retire_cached(impl)) {
        if (dispose) {
            arena_cache_t* cache = keel_mem_current_cache();
            if (cache && cache->manager_count < ARENA_CACHE_CAP) {
                cache->managers[cache->manager_count++] = impl;
            } else {
                free(impl);
            }
        }
        return;
    }
    keel_mem_lock_chunks();
    enum arena_state state = keel_mem_admit_arena(lease);
    if (state == ARENA_PRIVATE_BUSY) state = share_arena(lease);
    if (state == ARENA_SHARED_BUSY) retire_shared(impl);
    /* A locally retired handle has already closed its bindings.
     * Dispose requires any concurrent handle operations to have finished. */
    if (dispose) keel_mem_release_arena_lease(lease);
    keel_mem_unlock_chunks();
}

KEEL_WASM_ABI void keel_chunk_mgr_destroy(keel_chunk_mgr_t* mgr) { finish_arena(mgr, false); }
KEEL_WASM_ABI void keel_chunk_mgr_dispose(keel_chunk_mgr_t* mgr) { finish_arena(mgr, true); }

KEEL_WASM_ABI keel_chunk_mgr_stats_t keel_chunk_mgr_stats(const keel_chunk_mgr_t* mgr) {
    keel_chunk_mgr_stats_t stats = {0};
    if (!mgr) return stats;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    enum arena_state state = admit_manager(impl);
    if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) stats = lease->stats;
    keel_mem_leave_arena(lease, state);
    return stats;
}

#if defined(KEEL_NATIVE_ARENA_OBS)
typedef struct {
    uint64_t bytes;
    size_t chunks;
    size_t largest;
} stage_mem_site_t;

static uint64_t stage_mem_rss(void) {
#if defined(__APPLE__)
    mach_task_basic_info_data_t info;
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count) == KERN_SUCCESS)
        return info.resident_size;
#elif defined(__linux__)
    FILE* statm = fopen("/proc/self/statm", "r");
    long pages = 0, resident = 0;
    if (statm) {
        if (fscanf(statm, "%ld %ld", &pages, &resident) != 2) resident = 0;
        fclose(statm);
    }
    long page_size = sysconf(_SC_PAGESIZE);
    if (resident > 0 && page_size > 0) return (uint64_t)resident * (uint64_t)page_size;
#endif
    return 0;
}

static uint64_t stage_mem_peak_rss(void) {
#if defined(__APPLE__) || defined(__linux__)
    struct rusage usage;
    if (getrusage(RUSAGE_SELF, &usage) == 0) {
#if defined(__APPLE__)
        return (uint64_t)usage.ru_maxrss;
#else
        return (uint64_t)usage.ru_maxrss * 1024;
#endif
    }
#endif
    return 0;
}

static uint64_t stage_mem_census(const chunk_chain_t* chain, stage_mem_site_t* sites) {
    uint64_t total = 0;
    for (const chunk_record_t* entry = chain->first; entry; entry = entry->arena_next) {
        const arena_chunk_header_t* header = entry->base;
        size_t used = (size_t)header->header.used_bytes;
        size_t bytes = ALIGN_TO(used, KEEL_CHUNK_SIZE);
        total += bytes;
        stage_mem_site_t* site = &sites[header->birth.pc_stack_id];
        site->bytes += bytes;
        ++site->chunks;
        if (entry->kind == CHUNK_ARENA_LARGE) {
            size_t payload = used - header->header.arena_first_offset;
            if (payload > site->largest) site->largest = payload;
        }
    }
    return total;
}

static void stage_mem_show_site(const char* phase, unsigned id, stage_mem_site_t site) {
    fprintf(stderr, "kova stage memory site: %s chunk_bytes=%" PRIu64
            " chunks=%zu largest_large_bump_bytes=%zu stack=", phase, site.bytes, site.chunks, site.largest);
    uint64_t pcs[KEEL_MEM_PC_DEPTH];
    if (keel_mem_pc_lookup(id, pcs)) {
        for (unsigned i = 0; i < KEEL_MEM_PC_DEPTH && pcs[i]; ++i) {
#if defined(__APPLE__) || defined(__linux__)
            Dl_info symbol;
            if (dladdr((const void*)(uintptr_t)(pcs[i] - 1), &symbol) && symbol.dli_sname) {
                fprintf(stderr, "%s ", symbol.dli_sname);
                continue;
            }
#endif
            fprintf(stderr, "0x%" PRIx64 " ", pcs[i]);
        }
    } else {
        fputs(id == 0 ? "unattributed" : "census-overflow", stderr);
    }
    fputc('\n', stderr);
}

void keel_stage_mem_trace(const char* phase) {
    keel_mem_set_obs_mode(KEEL_MEM_CENSUS);
    const uint64_t rss = stage_mem_rss();
    const uint64_t peak_rss = stage_mem_peak_rss();
    stage_mem_site_t sites[KEEL_MEM_PC_OVERFLOW + 1] = {0};
    int64_t used = 0, allocations = 0;
    uint64_t chunks = 0;
    arena_mgr_t* mgr = keel_mem_current();
    if (mgr && !keel_mem_handle_is_custom(mgr)) {
        arena_lease_t* lease = &mgr->lease;
        enum arena_state state = admit_manager(mgr);
        if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
            used = lease->stats.used_bytes;
            allocations = lease->stats.live_objects;
            chunks = stage_mem_census(&lease->available, sites) + stage_mem_census(&lease->oversized, sites);
        }
        keel_mem_leave_arena(lease, state);
    }
    fprintf(stderr, "kova stage memory: %s rss_bytes=%" PRIu64 " peak_rss_bytes=%" PRIu64
            " arena_used_bytes=%" PRId64 " arena_chunk_bytes=%" PRIu64 " arena_allocations=%" PRId64 "\n",
            phase, rss, peak_rss, used, chunks, allocations);
    for (unsigned shown = 0; shown < 5; ++shown) {
        unsigned top = 0;
        for (unsigned i = 1; i <= KEEL_MEM_PC_OVERFLOW; ++i)
            if (sites[i].bytes > sites[top].bytes) top = i;
        if (!sites[top].bytes) break;
        stage_mem_show_site(phase, top, sites[top]);
        sites[top].bytes = 0;
    }
}

/* Both gate retries pass through the same three internal allocation frames. */
enum { ARENA_PC_SKIP = 3 };
#if !defined(__APPLE__) && !defined(_WIN32) && !defined(__GLIBC__)
typedef struct {
    uint64_t pcs[KEEL_MEM_PC_DEPTH];
    unsigned visited;
} arena_pc_capture_t;

static _Unwind_Reason_Code arena_capture_pc(struct _Unwind_Context* context, void* arg) {
    arena_pc_capture_t* capture = arg;
    unsigned frame = capture->visited++;
    if (frame < ARENA_PC_SKIP) return _URC_NO_REASON;
    capture->pcs[frame - ARENA_PC_SKIP] = _Unwind_GetIP(context);
    return frame + 1 == ARENA_PC_SKIP + KEEL_MEM_PC_DEPTH ? _URC_END_OF_STACK : _URC_NO_REASON;
}
#endif

/* The output lives in arena_alloc's frame, keeping that frame in the stack
 * captured here regardless of sibling-call optimization. */
static ARENA_NOINLINE void arena_grow(arena_mgr_t* mgr, chunk_record_t* entry, int64_t start,
                                    int64_t aligned, bool oversized, bool shared, bool locked,
                                    bool* needs_gate, keel_managed_ref_t* ref) {
    keel_chunk_hdr_t* hdr = entry->base;
    bool logical_growth = oversized || start > (int64_t)entry->logical_end - aligned;
    int64_t charge = aligned + (logical_growth ? (int64_t)ARENA_START : start - hdr->used_bytes);
    if (charge > mgr->public.budget_bytes - mgr->lease.stats.used_bytes) return;
    /* A logical boundary may arrive while this physical chunk still has
     * space. Reset the logical cursor without acquiring or recording a chunk. */
    if (!oversized && logical_growth) {
        int64_t next = (int64_t)ALIGN_TO((size_t)start, ARENA_ALIGNMENT);
        if (next <= (int64_t)KEEL_CHUNK_SIZE - aligned) {
            arena_set_logical_end(entry, (uint32_t)next + KEEL_CHUNK_SIZE - ARENA_START);
            *ref = arena_bump(&mgr->lease.stats, hdr, next, aligned, charge);
            return;
        }
    }

    uint32_t logical_remaining = logical_growth ? KEEL_CHUNK_SIZE - ARENA_START
                                                : (uint32_t)(entry->logical_end - start);
    /* Preserve the logical cursor's phase for later 16- and 64-byte bumps. */
    size_t phase = logical_growth ? 0 : (size_t)start % ARENA_ALIGNMENT;
    size_t block = oversized ? ALIGN_TO(aligned + ARENA_START, KEEL_CHUNK_SIZE) : KEEL_CHUNK_SIZE;
    entry = !oversized ? take_cached_chunk(keel_mem_current_cache()) : NULL;
    if (!entry) {
        if (!locked) { *needs_gate = true; return; }
        entry = acquire_arena_chunk(oversized ? CHUNK_ARENA_LARGE : CHUNK_ARENA, block);
        if (!entry) return;
    }
    keel_perf_count(oversized ? KEEL_PERF_chunk_slow_path_oversized : KEEL_PERF_chunk_slow_path_growth, 1);
    bind_arena_chunk(mgr, entry, shared);
    start = ARENA_START + (int64_t)phase;
    if (keel_rt_atomic_load(&arena_obs_mode, memory_order_relaxed) != KEEL_MEM_OBS_OFF) {
        /* A spill needs a fresh offset to break fixed-stride phase lock.
         * Leave room for the entire logical tail so it cannot spill again. */
        size_t payload = logical_growth ? (size_t)aligned : logical_remaining;
        size_t slack = block - (size_t)start - payload;
        size_t limit = slack < KEEL_MEM_MAX_START_OFFSET ? slack : KEEL_MEM_MAX_START_OFFSET;
        uint64_t sample = arena_mix((uintptr_t)entry->base ^ mgr->public.generation);
        uint16_t offset = (uint16_t)((sample % (limit / ARENA_ALIGNMENT + 1)) * ARENA_ALIGNMENT);
        start += offset;

#if defined(_WIN32)
        uint64_t pcs[KEEL_MEM_PC_DEPTH] = {0};
        void* frames[KEEL_MEM_PC_DEPTH];
        unsigned count = CaptureStackBackTrace(ARENA_PC_SKIP, KEEL_MEM_PC_DEPTH, frames, NULL);
        for (unsigned i = 0; i < count; ++i) pcs[i] = (uintptr_t)frames[i];
#elif defined(__APPLE__)
        uint64_t frames[ARENA_PC_SKIP + KEEL_MEM_PC_DEPTH] = {0};
        keel_debug_capture_pcs(frames, ARENA_PC_SKIP + KEEL_MEM_PC_DEPTH);
        const uint64_t* pcs = frames + ARENA_PC_SKIP;
#elif defined(__GLIBC__)
        /* Let libc provide unwinding for programs linked directly by LLD. */
        uint64_t pcs[KEEL_MEM_PC_DEPTH] = {0};
        void* frames[ARENA_PC_SKIP + KEEL_MEM_PC_DEPTH];
        int count = backtrace(frames, (int)(sizeof(frames) / sizeof(frames[0])));
        for (int i = ARENA_PC_SKIP; i < count; ++i)
            pcs[i - ARENA_PC_SKIP] = (uintptr_t)frames[i];
#else
        arena_pc_capture_t capture = {0};
        _Unwind_Backtrace(arena_capture_pc, &capture);
        const uint64_t* pcs = capture.pcs;
#endif
        ((arena_chunk_header_t*)entry->base)->birth = (keel_chunk_birth_t){
            .origin_mgr_id = mgr->public.mgr_id,
            .pc_stack_id = keel_mem_pc_intern(pcs),
            .start_offset = offset,
        };
    }
    arena_set_logical_end(entry, (uint32_t)start + logical_remaining);
    hdr = entry->base;
    hdr->arena_first_offset = (uint16_t)start;
    *ref = arena_bump(&mgr->lease.stats, hdr, start, aligned, charge);
}
#endif

static ARENA_NOINLINE keel_managed_ref_t arena_alloc(arena_mgr_t* mgr, size_t size, size_t alignment,
                                                     bool shared, bool locked, bool* needs_gate) {
    keel_managed_ref_t ref = {NULL, 0};
    arena_lease_t* lease = &mgr->lease;
    if (mgr->island_flags & KEEL_CHUNK_FROZEN) return ref;
    chunk_record_t* entry = mgr->current;
    keel_chunk_hdr_t* hdr = entry->base;
    int64_t start = (int64_t)ALIGN_TO((size_t)hdr->used_bytes, alignment);
    int64_t aligned = (int64_t)ALIGN_TO(size ? size : 1, alignment);
    bool oversized = size > ARENA_LARGE_THRESHOLD;
#if defined(KEEL_NATIVE_ARENA_OBS)
    /* Fold oversized requests into the same boundary check as other growth. */
    int64_t limit = (int64_t)entry->bump_limit - (int64_t)KEEL_CHUNK_SIZE * oversized;
    if (start > limit - aligned) {
        arena_grow(mgr, entry, start, aligned, oversized, shared, locked, needs_gate, &ref);
        return ref;
    }
    int64_t charge = aligned + start - hdr->used_bytes;
    if (charge > mgr->public.budget_bytes - lease->stats.used_bytes) return ref;
    return arena_bump(&lease->stats, hdr, start, aligned, charge);
#else
    bool grow = oversized || start > (int64_t)KEEL_CHUNK_SIZE - aligned;
    int64_t charge = aligned + (grow ? (int64_t)ARENA_START : start - hdr->used_bytes);
    if (charge > mgr->public.budget_bytes - lease->stats.used_bytes) return ref;
    if (grow) {
        entry = !oversized ? take_cached_chunk(keel_mem_current_cache()) : NULL;
        if (!entry) {
            if (!locked) { *needs_gate = true; return ref; }
            size_t block = oversized ? ALIGN_TO(aligned + ARENA_START, KEEL_CHUNK_SIZE) : KEEL_CHUNK_SIZE;
            entry = acquire_arena_chunk(oversized ? CHUNK_ARENA_LARGE : CHUNK_ARENA, block);
            if (!entry) return ref;
        }
#if !defined(KEEL_WASM_MINIMAL)
        keel_perf_count(oversized ? KEEL_PERF_chunk_slow_path_oversized : KEEL_PERF_chunk_slow_path_growth, 1);
#endif
        bind_arena_chunk(mgr, entry, shared);
        hdr = entry->base;
        start = ARENA_START;
    }
    return arena_bump(&lease->stats, hdr, start, aligned, charge);
#endif
}

static ARENA_NOINLINE keel_managed_ref_t alloc_from_arena(keel_chunk_mgr_t* mgr, size_t size, size_t alignment) {
    keel_managed_ref_t ref = {NULL, 0};
    if (!mgr || !arena_size_valid(size)) return ref;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    bool needs_gate = false;
    enum arena_state state = admit_manager(impl);
    if (state != ARENA_PRIVATE_BUSY && state != ARENA_SHARED_BUSY) return ref;
    ref = arena_alloc(impl, size, alignment, state == ARENA_SHARED_BUSY, false, &needs_gate);
    keel_mem_leave_arena(lease, state);
    if (!needs_gate) return ref;
    keel_mem_lock_chunks();
    state = admit_manager(impl);
    if (state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) {
        ref = arena_alloc(impl, size, alignment, state == ARENA_SHARED_BUSY, true, &needs_gate);
        keel_mem_leave_arena(lease, state);
    }
    keel_mem_unlock_chunks();
    return ref;
}

/* chunk_gate pins the index record itself. Pin the binding before reading the
 * lease pointer, since cached retirement can detach it without the gate.
 * Keep shared admission for live refs, or the gate alone for retired borrows. */
bool keel_mem_admit_arena_ref(chunk_record_t* entry, const void* ptr, const uint64_t* generation,
                            bool ending, enum arena_state* admitted) {
    unsigned expected = ARENA_BOUND;
    if (!keel_rt_atomic_cas(&entry->binding, &expected, ARENA_BOUND | ARENA_PINNED,
                                                memory_order_acquire, memory_order_relaxed)) return false;
    arena_lease_t* lease = entry->arena;
    enum arena_state state = keel_mem_admit_arena(lease);
    const keel_chunk_hdr_t* hdr = entry->base;
    bool valid = (state == ARENA_SHARED_BUSY || (ending ? state == ARENA_RETIRED_SHARED
                                                       : state == ARENA_PRIVATE_BUSY)) &&
                 (!generation || hdr->generation == *generation) && keel_mem_arena_contains(hdr, ptr);
    if (valid) {
        *admitted = state == ARENA_PRIVATE_BUSY ? share_arena(lease) : state;
    } else {
        keel_mem_leave_arena(lease, state);
    }
    keel_rt_atomic_and(&entry->binding, ~ARENA_PINNED, memory_order_release);
    return valid;
}

#if defined(KEEL_NATIVE_ARENA_OBS)
bool keel_mem_chunk_birth(keel_managed_ref_t ref, keel_chunk_birth_t* out) {
    if (!ref.ptr || !out) return false;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(keel_chunk_from_ptr(ref.ptr));
    enum arena_state state;
    bool found = false;
    if (entry && keel_mem_is_arena_chunk(entry) &&
        keel_mem_admit_arena_ref(entry, ref.ptr, &ref.generation, false, &state)) {
        const arena_chunk_header_t* chunk = entry->base;
        found = chunk->birth.origin_mgr_id != 0;
        if (found) *out = chunk->birth;
        keel_mem_leave_arena(entry->arena, state);
    }
    keel_mem_unlock_chunks();
    return found;
}
#endif

void keel_mem_adjust_arena_borrows(chunk_record_t* entry, int delta, enum arena_state state) {
    keel_chunk_hdr_t* hdr = entry->base;
    arena_lease_t* lease = entry->arena;
    lease->stats.active_borrows += delta;
    if (delta > 0 && hdr->active_borrows == 1) {
        chain_remove(arena_chain(entry), entry);
    } else if (delta < 0 && hdr->active_borrows == 0) {
        free(entry->legacy_borrows);
        entry->legacy_borrows = NULL;
        if (state == ARENA_SHARED_BUSY) {
            chain_append(arena_chain(entry), entry);
        } else {
            const bool poison = keel_mem_sanitize_enabled();
            if (poison) poison_arena_chunk(entry);
            --keel_mem_global_chunks.checked_out;
#if !defined(KEEL_WASM_MINIMAL)
            keel_alloc_track_domain_release(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
            if (entry->kind == CHUNK_ARENA) {
#if !defined(KEEL_WASM_MINIMAL) && !defined(__wasm__)
                if (try_quarantine_chunk(entry, poison)) return;
#endif
                chain_append(&keel_mem_cached_arena_chunks, entry);
                reclaim_arena_cache_overflow();
            } else {
                keel_mem_delete_chunk(entry);
            }
        }
    }
}

typedef struct arena_dma_pin {
    struct arena_dma_pin* next;
    keel_chunk_mgr_t* manager;
    const void* address;
    chunk_record_t* chunk;
    unsigned count;
} arena_dma_pin_t;

/* The chunk gate protects the pin list and prevents retirement from racing
 * the last release. Pins have separate identities from legacy ref borrows. */
static arena_dma_pin_t* arena_dma_pins;

static arena_dma_pin_t** find_dma_pin(keel_chunk_mgr_t* mgr, const void* ptr) {
    arena_dma_pin_t** link = &arena_dma_pins;
    while (*link && ((*link)->manager != mgr || (*link)->address != ptr)) link = &(*link)->next;
    return link;
}

static chunk_record_t* dma_chunk_in_chain(const chunk_chain_t* chain, const void* ptr) {
    for (chunk_record_t* entry = chain->first; entry; entry = entry->arena_next) {
        if (keel_mem_arena_contains(entry->base, ptr)) return entry;
    }
    return NULL;
}

static chunk_record_t* find_dma_chunk(arena_mgr_t* mgr, const void* ptr) {
    if (mgr->current && keel_mem_arena_contains(mgr->current->base, ptr)) return mgr->current;
    chunk_record_t* entry = dma_chunk_in_chain(&mgr->lease.available, ptr);
    if (entry) return entry;
    entry = dma_chunk_in_chain(&mgr->lease.oversized, ptr);
    if (entry) return entry;
    /* The pool's owned list is authoritative even after ordinary borrows
     * detach a chunk from the arena chains. The caller holds chunk_gate and
     * this manager's admission. Other managers can retire cached bindings
     * without the gate, so pin a binding before reading its lease pointer. */
    for (entry = keel_mem_global_chunks.owned_chunks; entry; entry = entry->pool_next) {
        unsigned expected = ARENA_BOUND;
        if (!keel_rt_atomic_cas(&entry->binding, &expected, ARENA_BOUND | ARENA_PINNED,
                                memory_order_acquire, memory_order_relaxed)) continue;
        bool owned = entry->arena == &mgr->lease;
        keel_rt_atomic_and(&entry->binding, ~ARENA_PINNED, memory_order_release);
        /* Admission keeps our own chunk bound and its range stable. Use
         * used_bytes so later pages of oversized chunks remain eligible. */
        if (owned && keel_mem_is_arena_chunk(entry) && keel_mem_arena_contains(entry->base, ptr)) return entry;
    }
    return NULL;
}
#endif

KEEL_WASM_ABI bool kova_arena_dma_pin(keel_chunk_mgr_t* mgr, const void* ptr) {
#if defined(KEEL_WASM_LEAN_MEM)
    (void)mgr;
    (void)ptr;
    return false;
#else
    if (!mgr || !ptr) return false;
    arena_mgr_t* impl = (arena_mgr_t*)mgr;
    arena_lease_t* lease = &impl->lease;
    bool pinned = false;
    keel_mem_lock_chunks();
    enum arena_state state = keel_mem_admit_arena(lease);
    if ((state == ARENA_PRIVATE_BUSY || state == ARENA_SHARED_BUSY) &&
        !impl->modal && lease->stats.active_borrows < INT32_MAX) {
        arena_dma_pin_t** link = find_dma_pin(mgr, ptr);
        arena_dma_pin_t* pin = *link;
        chunk_record_t* entry = pin ? pin->chunk : find_dma_chunk(impl, ptr);
        if (entry) {
            if (!pin) {
                pin = malloc(sizeof(*pin));
                if (pin) {
                    *pin = (arena_dma_pin_t){.manager = mgr, .address = ptr, .chunk = entry};
                    *link = pin;
                }
            }
            if (pin) {
                if (state == ARENA_PRIVATE_BUSY) state = share_arena(lease);
                ++pin->count;
                ++((keel_chunk_hdr_t*)entry->base)->active_borrows;
                keel_mem_adjust_arena_borrows(entry, 1, state);
                pinned = true;
            }
        }
    }
    keel_mem_leave_arena(lease, state);
    keel_mem_unlock_chunks();
    return pinned;
#endif
}

KEEL_WASM_ABI bool kova_arena_dma_unpin(keel_chunk_mgr_t* mgr, const void* ptr) {
#if defined(KEEL_WASM_LEAN_MEM)
    (void)mgr;
    (void)ptr;
    return false;
#else
    keel_mem_lock_chunks();
    arena_dma_pin_t** link = find_dma_pin(mgr, ptr);
    arena_dma_pin_t* pin = *link;
    if (!pin) {
        keel_mem_unlock_chunks();
        return false;
    }
    chunk_record_t* entry = pin->chunk;
    arena_lease_t* lease = entry->arena;
    enum arena_state state = keel_mem_admit_arena(lease);
    if (--pin->count == 0) {
        *link = pin->next;
        free(pin);
    }
    --((keel_chunk_hdr_t*)entry->base)->active_borrows;
    keel_mem_adjust_arena_borrows(entry, -1, state);
    /* Reclaiming the last oversized chunk can free a disposed manager. */
    if (state == ARENA_SHARED_BUSY) keel_mem_leave_arena(lease, state);
    keel_mem_unlock_chunks();
    return true;
#endif
}

KEEL_WASM_ABI kova_arena_dma_completion_t kova_arena_dma_final_completion(uint64_t operation) {
    return (kova_arena_dma_completion_t){operation};
}

typedef struct external_buffer_claim {
    struct external_buffer_claim* next;
    uint64_t id;
} external_buffer_claim_t;

enum { EXTERNAL_CLAIM_BUCKETS = 64 };
static external_buffer_claim_t* external_claims[EXTERNAL_CLAIM_BUCKETS];

KEEL_WASM_ABI uint64_t kova_external_buffer_claim(void) {
    external_buffer_claim_t* claim = malloc(sizeof(*claim));
    if (!claim) return 0;
    uint64_t id = keel_resource_next_incarnation();
    size_t bucket = id % EXTERNAL_CLAIM_BUCKETS;
    claim->id = id;
#if !defined(KEEL_WASM_LEAN_MEM)
    keel_mem_lock_chunks();
#endif
    claim->next = external_claims[bucket];
    external_claims[bucket] = claim;
#if !defined(KEEL_WASM_LEAN_MEM)
    keel_mem_unlock_chunks();
#endif
    return id;
}

KEEL_WASM_ABI bool kova_external_buffer_take_claim(uint64_t id) {
    if (!id) return false;
#if !defined(KEEL_WASM_LEAN_MEM)
    keel_mem_lock_chunks();
#endif
    external_buffer_claim_t** link = &external_claims[id % EXTERNAL_CLAIM_BUCKETS];
    while (*link && (*link)->id != id) link = &(*link)->next;
    external_buffer_claim_t* claim = *link;
    if (claim) *link = claim->next;
#if !defined(KEEL_WASM_LEAN_MEM)
    keel_mem_unlock_chunks();
#endif
    if (!claim) return false;
    free(claim);
    return true;
}

KEEL_WASM_ABI uint32_t keel_chunk_flags(const keel_chunk_hdr_t* chunk) {
    return chunk && chunk->island_flags ? *chunk->island_flags : 0;
}

KEEL_WASM_ABI keel_managed_ref_t keel_chunk_mgr_alloc(keel_chunk_mgr_t* mgr, size_t size) {
    return alloc_from_arena(mgr, size, ARENA_ALIGNMENT);
}

KEEL_WASM_ABI void* keel_chunk_mgr_alloc_bytes(keel_chunk_mgr_t* mgr, size_t size) {
    return alloc_from_arena(mgr, size, ARENA_BYTE_ALIGNMENT).ptr;
}

static bool arena_aligned_request(size_t size, size_t alignment, size_t* request) {
    if (size == 0) size = 8;
    size_t padding = alignment > ARENA_BYTE_ALIGNMENT ? alignment - ARENA_BYTE_ALIGNMENT : 0;
    if (size > SIZE_MAX - padding) return false;
    *request = size + padding;
    return true;
}

KEEL_WASM_ABI void* keel_chunk_mgr_alloc_aligned(keel_chunk_mgr_t* mgr, size_t size, size_t alignment) {
    if ((alignment & (alignment - 1)) != 0) {
        keel_trap(KEEL_RT_TRAP_TEXT("invalid scoped allocation alignment"));
    }
    size_t request;
    if (!arena_aligned_request(size, alignment, &request)) return NULL;
    uint8_t* base = keel_chunk_mgr_alloc_bytes(mgr, request);
    if (!base || alignment <= ARENA_BYTE_ALIGNMENT) return base;
    return base + ((-(uintptr_t)base) & (alignment - 1));
}

KEEL_WASM_ABI bool keel_island_root_fits_budget(int64_t budget_bytes, size_t size, size_t alignment) {
    size_t request;
    if (!arena_aligned_request(size, alignment, &request) || !arena_size_valid(request)) return false;
    size_t rounded = ALIGN_TO(request, (size_t)ARENA_BYTE_ALIGNMENT);
    // A fresh arena charges for its first header even if the root needs a second chunk.
    bool grow = request > ARENA_LARGE_THRESHOLD || rounded > KEEL_CHUNK_SIZE - ARENA_START;
    int64_t charge = (int64_t)(rounded + ARENA_START + (grow ? ARENA_START : 0));
    return charge <= budget_bytes;
}

KEEL_WASM_ABI void* keel_mem_cell_alloc(int64_t size, int64_t align) {
    void* cell = size >= 0 && align > 0
        ? keel_mem_scoped_alloc(keel_mem_current(), (size_t)size, (size_t)align)
        : NULL;
    if (!cell) keel_trap(KEEL_RT_TRAP_TEXT("UnsafeCell allocation failed"));
    return cell;
}

KEEL_WASM_ABI keel_chunk_mgr_t* keel_mem_island_arena_create(int64_t budget_bytes) {
#if defined(KEEL_WASM_LEAN_MEM)
    return keel_chunk_mgr_create(budget_bytes);
#else
    return keel_mem_create_chunk_mgr(budget_bytes, true);
#endif
}

#if !defined(KEEL_WASM_LEAN_MEM)
#if !defined(__wasm__)
keel_chunk_pool_t* keel_mem_pool_global(void) { return &keel_mem_global_chunks; }
chunk_chain_t* keel_mem_pool_cached_chain(void) { return &keel_mem_cached_arena_chunks; }
arena_cache_t* keel_mem_pool_cache_list(void) { return keel_mem_arena_caches; }

unsigned keel_mem_pool_cache_count(const arena_cache_t* cache) {
    return keel_rt_atomic_load(&cache->chunk_count, memory_order_relaxed);
}

uint64_t keel_mem_pool_cache_reused(const arena_cache_t* cache) {
    return keel_rt_atomic_load(&cache->reused, memory_order_relaxed);
}

unsigned keel_mem_pool_take_cached_count(arena_cache_t* cache) {
    return keel_rt_atomic_exchange(&cache->chunk_count, 0, memory_order_acq_rel);
}

/* The Kova compatibility APIs mirror these native C layouts. */
_Static_assert(sizeof(keel_chunk_pool_t) == 1096 && sizeof(chunk_record_t) == 112 &&
               sizeof(keel_chunk_hdr_t) == 48, "native chunk metadata ABI");

/* Native Kova reads only the chunk fields protected by the chunk gate and,
 * for borrow metadata, the arena binding admitted by this function. */
int keel_mem_admit_legacy_ref(chunk_record_t* entry, const void* ptr, uint64_t generation,
                              bool check_generation, bool ending) {
    enum arena_state state;
    if (!entry || !keel_mem_is_arena_chunk(entry) ||
        !keel_mem_admit_arena_ref(entry, ptr, check_generation ? &generation : NULL, ending, &state)) {
        return -1;
    }
    return state;
}

void keel_mem_store_legacy_borrow_slots(chunk_record_t* entry, int8_t* slots) {
    entry->legacy_borrows = slots;
}

void keel_mem_adjust_legacy_borrows(chunk_record_t* entry, int delta, enum arena_state state) {
    ((keel_chunk_hdr_t*)entry->base)->active_borrows += delta;
    keel_mem_adjust_arena_borrows(entry, delta, state);
}

void keel_mem_mark_chunk_frozen(chunk_record_t* entry) { entry->state = CHUNK_FROZEN; }
#endif

KEEL_WASM_ABI bool keel_mem_arena_owns(const keel_chunk_mgr_t* mgr, const void* ptr) {
    arena_mgr_t* arena = (arena_mgr_t*)mgr;
    keel_mem_lock_chunks();
    chunk_record_t* entry = keel_mem_find_chunk(keel_chunk_from_ptr(ptr));
    enum arena_state state;
    bool admitted = entry && keel_mem_is_arena_chunk(entry) &&
                    keel_mem_admit_arena_ref(entry, ptr, NULL, false, &state);
    bool valid = admitted && entry->arena == &arena->lease;
    if (admitted) keel_mem_leave_arena(entry->arena, state);
    keel_mem_unlock_chunks();
    /* A large allocation can start past its first aligned page. */
    for (entry = arena->lease.oversized.first; !valid && entry; entry = entry->arena_next) {
        valid = keel_mem_arena_contains(entry->base, ptr);
    }
    return valid;
}

KEEL_WASM_ABI void keel_mem_arena_set_frozen(keel_chunk_mgr_t* mgr, bool frozen) {
    arena_mgr_t* arena = (arena_mgr_t*)mgr;
    enum arena_state state = keel_mem_admit_arena(&arena->lease);
    arena->island_flags = frozen ? KEEL_CHUNK_FROZEN : 0;
    keel_mem_leave_arena(&arena->lease, state);
}

static void island_move_chunks(arena_mgr_t* parent, arena_mgr_t* child,
                               chunk_chain_t* target, chunk_chain_t* source) {
    for (chunk_record_t* entry = source->first; entry; entry = entry->arena_next) {
        keel_chunk_hdr_t* hdr = entry->base;
        hdr->mgr_id = parent->public.mgr_id;
        hdr->island_flags = &parent->island_flags;
        entry->arena = &parent->lease;
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_transfer(entry->base, KEEL_ALLOC_TRACK_CHUNK);
#endif
        /* Existing German values keep their allocation origin as a token. */
        if (!entry->origin) {
            entry->origin = &child->lease;
            ++child->lease.refs;
        }
    }
    parent->lease.refs += source->count;
    child->lease.refs -= source->count;
    keel_mem_chain_splice(target, source);
}

KEEL_WASM_ABI void keel_mem_arena_adopt(keel_chunk_mgr_t* dst, keel_chunk_mgr_t* src) {
    arena_mgr_t* dst_arena = (arena_mgr_t*)dst;
    arena_mgr_t* src_arena = (arena_mgr_t*)src;
    keel_mem_lock_chunks();
    enum arena_state dst_state = keel_mem_admit_arena(&dst_arena->lease);
    keel_mem_admit_arena(&src_arena->lease);
    island_move_chunks(dst_arena, src_arena, &dst_arena->lease.available, &src_arena->lease.available);
    island_move_chunks(dst_arena, src_arena, &dst_arena->lease.oversized, &src_arena->lease.oversized);
    dst_arena->lease.stats.used_bytes += src_arena->lease.stats.used_bytes;
    dst_arena->lease.stats.live_objects += src_arena->lease.stats.live_objects;
    dst_arena->current = src_arena->current;
    src_arena->public.chunk = NULL;
    src_arena->current = NULL;
    keel_mem_publish_arena(&src_arena->lease, ARENA_RETIRED_SHARED);
    keel_mem_release_arena_lease(&src_arena->lease);
    keel_mem_leave_arena(&dst_arena->lease, dst_state);
    keel_mem_unlock_chunks();
}
#endif

/* The Wasm micro pack omits native tracking and performance instrumentation. */
KEEL_WASM_ABI void keel_mem_island_event(void* island, unsigned event) {
#if !defined(KEEL_WASM_MINIMAL)
    switch (event) {
        case 0:
            keel_perf_count(KEEL_PERF_island_creates, 1);
            keel_alloc_track_domain_record(island, KEEL_ALLOC_TRACK_ISLAND, sizeof(keel_island_t));
            break;
        case 1: keel_perf_count(KEEL_PERF_island_freezes, 1); break;
        case 2: keel_perf_count(KEEL_PERF_island_adopts, 1); break;
        case 3: keel_alloc_track_domain_release(island, KEEL_ALLOC_TRACK_ISLAND); break;
    }
#else
    (void)island;
    (void)event;
#endif
}
