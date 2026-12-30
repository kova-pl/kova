#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#include "rt_mem_internal.h"

/* Kova owns both lists and uses only the low 32 bits as the atomic gate. */
static struct {
    union { uintptr_t align; KEEL_RT_ATOMIC(uint32_t) state; } gate;
    void* head;
    void* claims;
} foreign_shards[64];

KEEL_WASM_ABI void* keel_mem_foreign_shards(void) { return foreign_shards; }

static KEEL_RT_ATOMIC(void*) kova_text_root_arena;
KEEL_WASM_ABI void* kova_text_root_arena_load(void) {
    return keel_rt_atomic_load(&kova_text_root_arena, memory_order_acquire);
}
KEEL_WASM_ABI bool kova_text_root_arena_cas(void* created) {
    void* expected = NULL;
    return keel_rt_atomic_cas(&kova_text_root_arena, &expected, created,
                              memory_order_acq_rel, memory_order_acquire);
}

KEEL_WASM_ABI void keel_mem_spin_pause(void) {
#if !defined(__wasm__)
    keel_wait_spin_pause();
#endif
}

#if !defined(__wasm__)
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <malloc.h>
#endif
#include "rt_alloc_alignment.h"
#include "rt_memops_simd.h"
void* keel_mem_aligned_alloc(size_t alignment, size_t size) {
#if defined(_WIN32)
    return _aligned_malloc(size, alignment);
#else
    return aligned_alloc(alignment, size);
#endif
}

void keel_mem_aligned_free(void* ptr) {
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

#if defined(_WIN32)
#if defined(MEMORY_ALLOCATION_ALIGNMENT)
#define KEEL_MEM_SYS_WIN_ALIGN ((size_t)MEMORY_ALLOCATION_ALIGNMENT)
#else
#define KEEL_MEM_SYS_WIN_ALIGN (sizeof(void*) * 2)
#endif
_Static_assert(KEEL_MEM_SYS_WIN_ALIGN >= sizeof(void*) * 2,
               "Windows CRT alignment must cover malloc provenance");
_Static_assert((KEEL_MEM_SYS_WIN_ALIGN & (KEEL_MEM_SYS_WIN_ALIGN - 1)) == 0,
               "Windows CRT alignment must be a power of two");
#define KEEL_MEM_SYS_ORDINARY_ALIGN \
    (KOVA_MALLOC_ALIGNMENT > KEEL_MEM_SYS_WIN_ALIGN \
         ? KOVA_MALLOC_ALIGNMENT : KEEL_MEM_SYS_WIN_ALIGN)
#else
#define KEEL_MEM_SYS_ORDINARY_ALIGN KOVA_MALLOC_ALIGNMENT
#endif
_Static_assert((KEEL_MEM_SYS_ORDINARY_ALIGN & (KEEL_MEM_SYS_ORDINARY_ALIGN - 1)) == 0,
               "ordinary alignment must be a power of two");

static bool keel_mem_sys_alignment_valid(size_t align) {
    return align != 0 && (align & (align - 1)) == 0;
}

#if !defined(_WIN32)
static bool keel_mem_sys_round_size(size_t align, size_t bytes, size_t* rounded) {
    if (bytes > SIZE_MAX - (align - 1)) return false;
    *rounded = (bytes + align - 1) & ~(align - 1);
    return true;
}
#endif

/* System-allocator PAL. Alignment selects an immutable allocation family. */
void* keel_mem_sys_pal_alloc(size_t align, size_t bytes) {
    if (!keel_mem_sys_alignment_valid(align) || bytes == 0) return NULL;
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) return malloc(bytes);
#if defined(_WIN32)
    return _aligned_malloc(bytes, align);
#else
    size_t rounded = 0;
    if (!keel_mem_sys_round_size(align, bytes, &rounded)) return NULL;
    return aligned_alloc(align, rounded);
#endif
}

void keel_mem_sys_pal_free(void* ptr, size_t align) {
    if (!ptr || !keel_mem_sys_alignment_valid(align)) return;
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) {
        free(ptr);
        return;
    }
#if defined(_WIN32)
    _aligned_free(ptr);
#else
    free(ptr);
#endif
}

void* keel_mem_sys_pal_realloc(void* ptr, size_t old_bytes, size_t align, size_t new_bytes) {
#if defined(_WIN32)
    (void)old_bytes;
#endif
    if (!keel_mem_sys_alignment_valid(align)) return NULL;
    if (new_bytes == 0) {
        keel_mem_sys_pal_free(ptr, align);
        return NULL;
    }
    if (!ptr) return keel_mem_sys_pal_alloc(align, new_bytes);
    if (align <= KEEL_MEM_SYS_ORDINARY_ALIGN) return realloc(ptr, new_bytes);
#if defined(_WIN32)
    return _aligned_realloc(ptr, new_bytes, align);
#else
    void* replacement = keel_mem_sys_pal_alloc(align, new_bytes);
    if (!replacement) return NULL;
    size_t copy = old_bytes < new_bytes ? old_bytes : new_bytes;
    if (copy) keel_rt_memcpy_fast(replacement, ptr, copy);
    free(ptr);
    return replacement;
#endif
}

/* The registered value belongs to the exiting host thread or Windows fiber. */
static void drain_arena_cache(void);

#if defined(_WIN32)
static INIT_ONCE cache_once = INIT_ONCE_STATIC_INIT;
static DWORD cache_key;
static void CALLBACK exit_thread_cache(void* arg) {
    /* DeleteFiber can invoke this callback on behalf of a different fiber. */
    if (FlsGetValue(cache_key) == arg) FlsSetValue(cache_key, NULL);
    kova_mem_destroy_thread_cache(arg);
}
static BOOL CALLBACK create_cache_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    cache_key = FlsAlloc(exit_thread_cache);
    if (cache_key == FLS_OUT_OF_INDEXES) return FALSE;
    atexit(drain_arena_cache);
    return TRUE;
}
static bool init_cache_key(void) { return InitOnceExecuteOnce(&cache_once, create_cache_key, NULL, NULL) != 0; }
/* FLS keeps the cleanup callback attached to the fiber that owns this cache. */
arena_cache_t* keel_mem_current_cache(void) { return init_cache_key() ? FlsGetValue(cache_key) : NULL; }
static bool set_cache(arena_cache_t* cache) { return FlsSetValue(cache_key, cache) != 0; }
#else
static pthread_once_t cache_once = PTHREAD_ONCE_INIT;
static pthread_key_t cache_key;
static bool cache_key_ready;
static void exit_thread_cache(void* arg) { kova_mem_destroy_thread_cache(arg); }
static void create_cache_key(void) {
    cache_key_ready = pthread_key_create(&cache_key, exit_thread_cache) == 0;
    atexit(drain_arena_cache);
}
static bool init_cache_key(void) { return pthread_once(&cache_once, create_cache_key) == 0 && cache_key_ready; }
arena_cache_t* keel_mem_current_cache(void) { return init_cache_key() ? pthread_getspecific(cache_key) : NULL; }
static bool set_cache(arena_cache_t* cache) { return pthread_setspecific(cache_key, cache) == 0; }
#endif

static void drain_arena_cache(void) {
    arena_cache_t* cache = keel_mem_current_cache();
    if (cache && set_cache(NULL)) kova_mem_destroy_thread_cache(cache);
    keel_mem_drain_shared_cache();
}

bool keel_mem_cache_attach(arena_cache_t* cache) { return init_cache_key() && set_cache(cache); }
#endif

KEEL_WASM_ABI uint64_t keel_resource_next_incarnation(void) {
    static KEEL_RT_ATOMIC(uint64_t) last_resource_incarnation;
#if !defined(__wasm__)
    // Reserve (last, last + 4096]. Never form an exclusive upper bound
    // beyond UINT64_MAX. Unused IDs on thread exit are retired forever.
    static KEEL_THREAD_LOCAL uint64_t tls_next, tls_limit;
    if (tls_next == tls_limit) {
        uint64_t last = keel_rt_atomic_load(&last_resource_incarnation, memory_order_relaxed);
        do {
            if (last > UINT64_MAX - 4096) {
                keel_trap(KEEL_RT_TRAP_TEXT("resource incarnation counter exhausted"));
            }
        } while (!keel_rt_atomic_cas_weak(&last_resource_incarnation, &last, last + 4096,
                                         memory_order_relaxed, memory_order_relaxed));
        tls_next = last;
        tls_limit = last + 4096;
    }
    return ++tls_next;
#else
    uint64_t last = keel_rt_atomic_load(&last_resource_incarnation, memory_order_relaxed);
    do {
        if (last == UINT64_MAX) {
            keel_trap(KEEL_RT_TRAP_TEXT("resource incarnation counter exhausted"));
        }
    } while (!keel_rt_atomic_cas_weak(&last_resource_incarnation, &last, last + 1,
                                     memory_order_relaxed, memory_order_relaxed));
    return last + 1;
#endif
}

#if !defined(__wasm__)
#include <inttypes.h>
#include <stdio.h>
#if !defined(_WIN32)
#include <sys/mman.h>
#endif
#if defined(__APPLE__)
#include <mach/mach.h>
#include "kova/runtime/rt_debug.h"
#endif
#if defined(__APPLE__) || defined(__linux__)
#include <dlfcn.h>
#include <sys/resource.h>
#include <unistd.h>
#endif
#if defined(__SANITIZE_ADDRESS__)
#define KOVA_RT_COMPILE_ASAN 1
#elif defined(__has_feature)
#if __has_feature(address_sanitizer)
#define KOVA_RT_COMPILE_ASAN 1
#endif
#endif
#if defined(KOVA_RT_COMPILE_ASAN)
void __asan_poison_memory_region(const volatile void* addr, size_t size);
void __asan_unpoison_memory_region(const volatile void* addr, size_t size);
#elif defined(__linux__) && (defined(__GNUC__) || defined(__clang__))
extern void __asan_poison_memory_region(const volatile void* addr, size_t size) __attribute__((weak));
extern void __asan_unpoison_memory_region(const volatile void* addr, size_t size) __attribute__((weak));
#endif
#if defined(__GLIBC__)
#include <execinfo.h>
#elif !defined(__APPLE__) && !defined(_WIN32)
#include <unwind.h>
#endif

/* Storage only. Arena logic and synchronization of these fields live in Kova. */
keel_chunk_pool_t keel_mem_global_chunks;
chunk_chain_t keel_mem_cached_arena_chunks;
arena_cache_t* keel_mem_arena_caches;
static struct {
    uintptr_t index[1024];
    KEEL_RT_ATOMIC(int32_t) sanitize, quarantine;
    uintptr_t quarantined[8], quarantine_next;
    KEEL_RT_ATOMIC(uint64_t) next_generation;
} pool_storage = {.next_generation = 1};
#if !defined(KEEL_WASM_MINIMAL)
static struct {
    KEEL_RT_ATOMIC(uint32_t) mode;
    KEEL_RT_ATOMIC(int64_t) warn_bytes;
    KEEL_RT_ATOMIC(uint64_t) stacks[KEEL_MEM_PC_SLOTS][KEEL_MEM_PC_DEPTH];
} obs_storage = {.warn_bytes = -1};
#endif
static void* dma_pins;

void* keel_mem_pool_storage(void) { return &pool_storage; }
#if !defined(KEEL_WASM_MINIMAL)
void* keel_mem_obs_storage(void) { return &obs_storage; }
#endif
void* keel_mem_dma_slot(void) { return &dma_pins; }
keel_chunk_pool_t* keel_mem_pool_global(void) { return &keel_mem_global_chunks; }
chunk_chain_t* keel_mem_pool_cached_chain(void) { return &keel_mem_cached_arena_chunks; }
arena_cache_t** keel_mem_cache_list_slot(void) { return &keel_mem_arena_caches; }

#if !defined(KEEL_WASM_MINIMAL)
_Static_assert(sizeof(keel_chunk_pool_t) == 1096 && sizeof(keel_chunk_hdr_t) == 48 &&
               sizeof(keel_chunk_birth_t) == 16, "native arena ABI");
_Static_assert(sizeof(obs_storage) + (sizeof(keel_chunk_birth_t) + sizeof(uint16_t) +
               2 * sizeof(uint32_t)) * ((1ULL << 30) / KEEL_CHUNK_SIZE) <= 512 * 1024,
               "arena observation metadata budget");
_Static_assert(sizeof(kova_arena_site_attribution_t) == 40 &&
               sizeof(kova_arena_attribution_report_t) == 176,
               "arena attribution report ABI");
_Static_assert(sizeof(keel_island_t) == 88 &&
               offsetof(keel_island_t, chunk_mgr) == 16 &&
               offsetof(keel_island_t, pin_depth) == 32 &&
               offsetof(keel_island_t, island_refs) == 40 &&
               offsetof(keel_island_t, import_count) == 56,
               "native island census ABI");
#endif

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
static keel_os_mutex_t chunk_gate = KEEL_OS_MUTEX_INITIALIZER;

void keel_mem_lock_chunks(void) { keel_os_mutex_lock(&chunk_gate); }
#endif

void keel_mem_unlock_chunks(void) { keel_os_mutex_unlock(&chunk_gate); }

#if defined(KOVA_RT_COMPILE_ASAN)
bool keel_mem_asan_active(void) { return true; }
void keel_mem_asan_poison(void* addr, size_t size) {
    if (addr && size) __asan_poison_memory_region(addr, size);
}
void keel_mem_asan_unpoison(void* addr, size_t size) {
    if (addr && size) __asan_unpoison_memory_region(addr, size);
}
#else
typedef void (*kova_asan_region_fn)(const volatile void*, size_t);
static KEEL_RT_ATOMIC(int32_t) g_asan_probe_state = 0; /* 0=uninit, 1=absent, 2=present */
static KEEL_RT_ATOMIC(uintptr_t) g_asan_poison_fn = 0;
static KEEL_RT_ATOMIC(uintptr_t) g_asan_unpoison_fn = 0;

static bool kova_asan_probe_slow(void) {
    uintptr_t poison = 0;
    uintptr_t unpoison = 0;
#if defined(__linux__) && (defined(__GNUC__) || defined(__clang__))
    if (__asan_poison_memory_region && __asan_unpoison_memory_region) {
        kova_asan_region_fn pf = __asan_poison_memory_region;
        kova_asan_region_fn uf = __asan_unpoison_memory_region;
        memcpy(&poison, &pf, sizeof(poison));
        memcpy(&unpoison, &uf, sizeof(unpoison));
    }
#endif
#if defined(__APPLE__) || defined(__linux__)
    if (!poison || !unpoison) {
        void* p = dlsym(RTLD_DEFAULT, "__asan_poison_memory_region");
        void* u = dlsym(RTLD_DEFAULT, "__asan_unpoison_memory_region");
        if (p && u) {
            poison = (uintptr_t)p;
            unpoison = (uintptr_t)u;
        }
    }
#endif
    int32_t resolved = (poison && unpoison) ? 2 : 1;
    if (resolved == 2) {
        keel_rt_atomic_store(&g_asan_poison_fn, poison, memory_order_relaxed);
        keel_rt_atomic_store(&g_asan_unpoison_fn, unpoison, memory_order_relaxed);
    }
    int32_t expected = 0;
    if (!keel_rt_atomic_cas(&g_asan_probe_state, &expected, resolved,
                            memory_order_release, memory_order_acquire)) {
        resolved = expected;
    }
    return resolved == 2;
}

bool keel_mem_asan_active(void) {
    int32_t state = keel_rt_atomic_load(&g_asan_probe_state, memory_order_acquire);
    if (state != 0) return state == 2;
    return kova_asan_probe_slow();
}

void keel_mem_asan_poison(void* addr, size_t size) {
    if (!addr || size == 0 || !keel_mem_asan_active()) return;
    uintptr_t raw = keel_rt_atomic_load(&g_asan_poison_fn, memory_order_relaxed);
    kova_asan_region_fn fn = NULL;
    memcpy(&fn, &raw, sizeof(fn));
    if (fn) fn(addr, size);
}

void keel_mem_asan_unpoison(void* addr, size_t size) {
    if (!addr || size == 0 || !keel_mem_asan_active()) return;
    uintptr_t raw = keel_rt_atomic_load(&g_asan_unpoison_fn, memory_order_relaxed);
    kova_asan_region_fn fn = NULL;
    memcpy(&fn, &raw, sizeof(fn));
    if (fn) fn(addr, size);
}
#endif

void* keel_mem_page_alloc(size_t size) {
#if defined(_WIN32)
    /* VirtualAlloc reservations provide the required 64 KiB alignment. */
    _Static_assert(KEEL_CHUNK_SIZE == 65536, "Windows chunk alignment");
    return VirtualAlloc(NULL, size, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
#else
    return aligned_alloc(KEEL_CHUNK_SIZE, size);
#endif
}

void keel_mem_page_free(void* ptr) {
#if defined(_WIN32)
    VirtualFree(ptr, 0, MEM_RELEASE);
#else
    free(ptr);
#endif
}

bool keel_mem_page_reclaim(void* base) {
#if defined(MADV_FREE)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_FREE) == 0;
#elif defined(MADV_DONTNEED)
    return madvise(base, KEEL_CHUNK_SIZE, MADV_DONTNEED) == 0;
#else
    (void)base;
    return false;
#endif
}

bool keel_mem_page_protect(void* base, bool protect) {
#if defined(_WIN32)
    DWORD old;
    return VirtualProtect(base, KEEL_CHUNK_SIZE, protect ? PAGE_NOACCESS : PAGE_READWRITE, &old) != 0;
#else
    return mprotect(base, KEEL_CHUNK_SIZE, protect ? PROT_NONE : PROT_READ | PROT_WRITE) == 0;
#endif
}

uintptr_t* keel_mem_owner_slot(void) {
    static KEEL_THREAD_LOCAL uintptr_t owner;
    return &owner;
}

uint64_t keel_mem_resident_bytes(void) {
#if defined(__APPLE__)
    mach_task_basic_info_data_t info;
    mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
    if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count) == KERN_SUCCESS)
        return info.resident_size;
#elif defined(__linux__)
    FILE* statm = fopen("/proc/self/statm", "r");
    long pages = 0, resident = 0;
    if (!statm) return 0;
    int fields = fscanf(statm, "%ld %ld", &pages, &resident);
    fclose(statm);
    long page_size = sysconf(_SC_PAGESIZE);
    if (fields == 2 && resident > 0 && page_size > 0) return (uint64_t)resident * (uint64_t)page_size;
#endif
    return 0;
}

uint64_t keel_mem_peak_resident_bytes(void) {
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

void keel_mem_print_warning(int64_t used, int64_t threshold, int64_t budget) {
    fprintf(stderr, "kova arena high-watermark: peak used_bytes=%" PRId64
            " budget=%" PRId64 " arena_budget=%" PRId64 "\n", used, threshold, budget);
}

/* ── M28: Arena Bloat High-Water-Mark Guard + std.mem.audit ArenaStats ────── */

extern void* keel_mem_audit_storage(void);

enum {
    AUDIT_WORD_ENABLED = 0,
    AUDIT_WORD_ARENA_PEAK_BYTES = 8,
    AUDIT_WORD_ARENA_RESET_COUNT = 9,
    AUDIT_WORD_ARENA_ALLOC_COUNT = 10,
    AUDIT_WORD_ARENA_BLOAT_WARNINGS = 11,
};

static KEEL_RT_ATOMIC(int64_t) g_arena_bloat_env_bytes = -2;

static bool parse_strict_u64_env(const char* text, uint64_t* out) {
    if (!text || !*text) return false;
    uint64_t val = 0;
    for (const unsigned char* p = (const unsigned char*)text; *p; ++p) {
        if (*p < '0' || *p > '9') return false;
        uint64_t digit = (uint64_t)(*p - '0');
        if (val > (UINT64_MAX - digit) / 10ULL) return false;
        val = val * 10ULL + digit;
    }
    *out = val;
    return true;
}

static bool sanitize_flag_enabled_local(void) {
    int32_t value = keel_rt_atomic_load(&pool_storage.sanitize, memory_order_relaxed);
    if (value == 0) {
        const char* text = getenv("KOVA_SANITIZE_MEM");
        if (!text) text = getenv("KEEL_SANITIZE_MEM");
        bool enabled = false;
        if (text && text[0] != '\0') {
            enabled = !(text[0] == '0' && text[1] == '\0');
        }
        int32_t initial = enabled ? 2 : 1;
        int32_t expected = 0;
        if (keel_rt_atomic_cas(&pool_storage.sanitize, &expected, initial,
                               memory_order_relaxed, memory_order_relaxed)) {
            value = initial;
        } else {
            value = keel_rt_atomic_load(&pool_storage.sanitize, memory_order_relaxed);
        }
    }
    return value == 2;
}

int64_t keel_mem_arena_bloat_threshold(void) {
    int64_t env_bytes = keel_rt_atomic_load(&g_arena_bloat_env_bytes, memory_order_relaxed);
    if (env_bytes == -2) {
        int64_t resolved = -1;
        const char* kb_str = getenv("KOVA_ARENA_WARN_KB");
        if (kb_str) {
            uint64_t kb = 0;
            if (parse_strict_u64_env(kb_str, &kb) && kb > 0 && kb <= (uint64_t)INT64_MAX / 1024ULL) {
                resolved = (int64_t)(kb * 1024ULL);
            } else {
                resolved = 0;
            }
        } else {
            const char* mb_str = getenv("KOVA_ARENA_WARN_MB");
            if (mb_str) {
                uint64_t mb = 0;
                if (parse_strict_u64_env(mb_str, &mb) && mb > 0 && mb <= (uint64_t)INT64_MAX / (1024ULL * 1024ULL)) {
                    resolved = (int64_t)(mb * 1024ULL * 1024ULL);
                } else {
                    resolved = 0;
                }
            }
        }
        int64_t expected = -2;
        if (keel_rt_atomic_cas(&g_arena_bloat_env_bytes, &expected, resolved,
                               memory_order_relaxed, memory_order_relaxed)) {
            env_bytes = resolved;
        } else {
            env_bytes = keel_rt_atomic_load(&g_arena_bloat_env_bytes, memory_order_relaxed);
        }
    }
    if (env_bytes >= 0) return env_bytes;
    return sanitize_flag_enabled_local() ? (64LL * 1024LL * 1024LL) : 0;
}

bool keel_mem_arena_tracking_active(void) {
    if (keel_mem_arena_bloat_threshold() > 0) return true;
    KEEL_RT_ATOMIC(uint64_t)* words = (KEEL_RT_ATOMIC(uint64_t)*)keel_mem_audit_storage();
    return keel_rt_atomic_load(&words[AUDIT_WORD_ENABLED], memory_order_relaxed) != 0;
}

void keel_mem_arena_record_peak(uint64_t peak_bytes) {
    if (peak_bytes == 0) return;
    KEEL_RT_ATOMIC(uint64_t)* words = (KEEL_RT_ATOMIC(uint64_t)*)keel_mem_audit_storage();
    uint64_t cur = keel_rt_atomic_load(&words[AUDIT_WORD_ARENA_PEAK_BYTES], memory_order_relaxed);
    while (peak_bytes > cur) {
        if (keel_rt_atomic_cas_weak(&words[AUDIT_WORD_ARENA_PEAK_BYTES], &cur, peak_bytes,
                                    memory_order_relaxed, memory_order_relaxed)) {
            return;
        }
    }
}

void keel_mem_arena_record_reset(void) {
    KEEL_RT_ATOMIC(uint64_t)* words = (KEEL_RT_ATOMIC(uint64_t)*)keel_mem_audit_storage();
    keel_rt_atomic_add(&words[AUDIT_WORD_ARENA_RESET_COUNT], 1ULL, memory_order_relaxed);
}

void keel_mem_arena_record_allocs(uint64_t count) {
    if (count == 0) return;
    KEEL_RT_ATOMIC(uint64_t)* words = (KEEL_RT_ATOMIC(uint64_t)*)keel_mem_audit_storage();
    keel_rt_atomic_add(&words[AUDIT_WORD_ARENA_ALLOC_COUNT], count, memory_order_relaxed);
}

void keel_mem_arena_check_bloat(const char* label, uint64_t peak_bytes, uint64_t reset_count, uint64_t alloc_count) {
    int64_t threshold = keel_mem_arena_bloat_threshold();
    KEEL_RT_ATOMIC(uint64_t)* words = (KEEL_RT_ATOMIC(uint64_t)*)keel_mem_audit_storage();
    bool audit_on = keel_rt_atomic_load(&words[AUDIT_WORD_ENABLED], memory_order_relaxed) != 0;
    if (threshold <= 0 && !audit_on) return;
    if (peak_bytes > 0) keel_mem_arena_record_peak(peak_bytes);
    if (threshold > 0 && peak_bytes >= (uint64_t)threshold && reset_count == 0 && alloc_count > 0) {
        keel_rt_atomic_add(&words[AUDIT_WORD_ARENA_BLOAT_WARNINGS], 1ULL, memory_order_relaxed);
        const char* safe_label = (label && *label) ? label : "unnamed";
        if (peak_bytes >= 1024ULL * 1024ULL) {
            fprintf(stderr,
                    "[kova:mem] ARENA BLOAT WARNING: arena \"%s\" peak=%" PRIu64 " MiB | resets=0 | allocs=%" PRIu64 "\n"
                    "  Hint: Arena grew monotonically without reset(). Wrap each loop iteration in `ScopeArena.scoped(...)` or `scratch.step(...)` / `arena.reset()`.\n",
                    safe_label, peak_bytes / (1024ULL * 1024ULL), alloc_count);
        } else {
            uint64_t kib = (peak_bytes + 1023ULL) / 1024ULL;
            fprintf(stderr,
                    "[kova:mem] ARENA BLOAT WARNING: arena \"%s\" peak=%" PRIu64 " KiB | resets=0 | allocs=%" PRIu64 "\n"
                    "  Hint: Arena grew monotonically without reset(). Wrap each loop iteration in `ScopeArena.scoped(...)` or `scratch.step(...)` / `arena.reset()`.\n",
                    safe_label, kib, alloc_count);
        }
        fflush(stderr);
    }
}

void keel_mem_arena_check_bloat_cstr(const char* label, uint64_t peak_bytes, uint64_t reset_count, uint64_t alloc_count) {
    keel_mem_arena_check_bloat(label, peak_bytes, reset_count, alloc_count);
}

void keel_mem_arena_bloat_suppress_current_process(void) {
    keel_rt_atomic_store(&g_arena_bloat_env_bytes, 0, memory_order_relaxed);
}

void keel_mem_copy_label(char* dst, size_t cap, const char* src) {
    if (!dst || cap == 0) return;
    if (!src) { dst[0] = '\0'; return; }
    size_t i = 0;
    while (i + 1 < cap && src[i] != '\0') {
        dst[i] = src[i];
        ++i;
    }
    dst[i] = '\0';
}

void keel_mem_print_stage(const char* phase, uint64_t rss, uint64_t peak, int64_t used,
                          uint64_t bytes, int64_t objects) {
    fprintf(stderr, "kova stage memory: %s rss_bytes=%" PRIu64 " peak_rss_bytes=%" PRIu64
            " arena_used_bytes=%" PRId64 " arena_chunk_bytes=%" PRIu64 " arena_allocations=%" PRId64 "\n",
            phase, rss, peak, used, bytes, objects);
}

#if !defined(KEEL_WASM_MINIMAL)
void keel_mem_print_site(const char* phase, unsigned id, uint64_t bytes, size_t chunks, size_t largest) {
    fprintf(stderr, "kova stage memory site: %s chunk_bytes=%" PRIu64
            " chunks=%zu largest_large_bump_bytes=%zu stack=", phase, bytes, chunks, largest);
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

uint64_t kova_mem_obs_per_chunk_metadata_bytes(void) {
    return (uint64_t)(sizeof(keel_chunk_birth_t) + sizeof(uint16_t) + 2 * sizeof(uint32_t));
}

uint64_t kova_mem_obs_metadata_bytes_1gib(void) {
    return (uint64_t)sizeof(obs_storage) +
           kova_mem_obs_per_chunk_metadata_bytes() * ((1ULL << 30) / KEEL_CHUNK_SIZE);
}

void kova_mem_attribution_classify(kova_arena_attribution_report_t* report,
                                   uint64_t growth_threshold_bytes,
                                   uint64_t observed_resets,
                                   uint64_t dropped_release_events,
                                   uint64_t tracker_dropped_events) {
    if (!report) return;
    report->dropped_release_events = dropped_release_events;
    if (dropped_release_events > 0) {
        report->uncertainty_flags |= KOVA_ARENA_UNCERTAINTY_MISSING_RELEASE;
    }
    if (tracker_dropped_events > 0) {
        report->uncertainty_flags |= KOVA_ARENA_UNCERTAINTY_TRACKER_DROPPED;
    }
    /* Strict safety invariant: diagnostic attribution is never a license to free/reclaim. */
    report->is_reclamation_license = false;
    report->is_confirmed_leak = false;

    if ((report->uncertainty_flags &
         (KOVA_ARENA_UNCERTAINTY_MISSING_RELEASE | KOVA_ARENA_UNCERTAINTY_TRACKER_DROPPED)) != 0) {
        report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_UNCERTAIN;
        return;
    }
    if (report->island_mode == (uint32_t)KEEL_ISLAND_FROZEN_RO || report->frozen_refs > 0) {
        report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_INTENTIONAL_FROZEN;
        return;
    }
    if (report->pin_depth > 0 || report->active_borrows > 0) {
        report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_INTENTIONAL_PINNED;
        return;
    }
    if (growth_threshold_bytes > 0 &&
        report->committed_chunk_bytes >= growth_threshold_bytes &&
        observed_resets == 0) {
        if (report->unattributed_bytes > report->attributed_bytes) {
            report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_UNCERTAIN;
        } else {
            report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_SUSPECT_GROWTH;
        }
        return;
    }
    report->retention_class = (uint32_t)KOVA_ARENA_RETENTION_BOUNDED_LIVE;
}

#if !defined(__APPLE__) && !defined(_WIN32) && !defined(__GLIBC__)
struct arena_unwind { uint64_t* pcs; unsigned count; unsigned capacity; };
static _Unwind_Reason_Code capture_frame(struct _Unwind_Context* ctx, void* arg) {
    struct arena_unwind* unwind = arg;
    unsigned frame = unwind->count++;
    if (frame < unwind->capacity) unwind->pcs[frame] = _Unwind_GetIP(ctx);
    return frame + 1 == unwind->capacity ? _URC_END_OF_STACK : _URC_NO_REASON;
}
#endif

uint32_t keel_mem_capture_stack_id(uint64_t caller_pc) {
    enum { raw_capacity = 16 };
    uint64_t pcs[KEEL_MEM_PC_DEPTH] = {0};
    uint64_t raw[raw_capacity] = {0};
    size_t raw_count = 0;
#if defined(_WIN32)
    void* frames[raw_capacity];
    USHORT captured = CaptureStackBackTrace(0, raw_capacity, frames, NULL);
    raw_count = captured;
    for (size_t i = 0; i < raw_count; ++i) raw[i] = (uintptr_t)frames[i];
#elif defined(__APPLE__)
    raw_count = keel_debug_capture_pcs(raw, raw_capacity);
#elif defined(__GLIBC__)
    void* frames[raw_capacity];
    int captured = backtrace(frames, raw_capacity);
    if (captured > 0) raw_count = (size_t)captured;
    for (size_t i = 0; i < raw_count; ++i) raw[i] = (uintptr_t)frames[i];
#else
    struct arena_unwind unwind = {raw, 0, raw_capacity};
    _Unwind_Backtrace(capture_frame, &unwind);
    raw_count = unwind.count < raw_capacity ? unwind.count : raw_capacity;
#endif

    size_t start = raw_count;
    if (caller_pc) {
        for (size_t i = 0; i < raw_count; ++i) {
            if (raw[i] == caller_pc) {
                start = i;
                break;
            }
        }
    }
    if (start < raw_count) {
        size_t count = raw_count - start;
        if (count > KEEL_MEM_PC_DEPTH) count = KEEL_MEM_PC_DEPTH;
        memcpy(pcs, raw + start, count * sizeof(pcs[0]));
    } else {
        size_t skip =
#if defined(__APPLE__)
            2;
#else
            3;
#endif
        for (size_t i = 0; i < KEEL_MEM_PC_DEPTH && skip + i < raw_count; ++i) {
            pcs[i] = raw[skip + i];
        }
        if (caller_pc) pcs[0] = caller_pc;
    }
    return keel_mem_pc_intern(pcs);
}
#endif /* !defined(KEEL_WASM_MINIMAL) */
#else
int64_t keel_mem_arena_bloat_threshold(void) { return 0; }
bool keel_mem_arena_tracking_active(void) { return false; }
void keel_mem_arena_record_peak(uint64_t peak_bytes) { (void)peak_bytes; }
void keel_mem_arena_record_reset(void) {}
void keel_mem_arena_record_allocs(uint64_t count) { (void)count; }
void keel_mem_arena_check_bloat(const char* label, uint64_t peak_bytes, uint64_t reset_count, uint64_t alloc_count) {
    (void)label; (void)peak_bytes; (void)reset_count; (void)alloc_count;
}
void keel_mem_arena_check_bloat_cstr(const char* label, uint64_t peak_bytes, uint64_t reset_count, uint64_t alloc_count) {
    (void)label; (void)peak_bytes; (void)reset_count; (void)alloc_count;
}
void keel_mem_arena_bloat_suppress_current_process(void) {}
void keel_mem_copy_label(char* dst, size_t cap, const char* src) {
    (void)dst; (void)cap; (void)src;
}
#endif
