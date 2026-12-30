// verify_cmd: cc -std=c11 -Wall -Wextra -O2 -pthread -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c runtime/native/rt_host_daemon_pal.c tests/rt_c99/test_rt_lazy_tls.c -o /tmp/f1a_test_rt_lazy_tls && /tmp/f1a_test_rt_lazy_tls && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
/* Native backing storage and OS calls used by runtime/core. Kova forbids
 * module-level mutable globals, including the process-wide crash packet. */
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_debug.h"
#include "kova/runtime/rt_sim.h"
#include "kova/runtime/rt_test.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(_WIN32)
#include "rt_windows_utf8.h"
#elif defined(__APPLE__)
#include <pthread.h>
#elif defined(__linux__)
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>
#endif

#if defined(__linux__)
#include "kova/runtime/rt_obs_stub.h"
#pragma weak keel_obs_record_process_fatal
#endif

static atomic_flag kova_domain_gate = ATOMIC_FLAG_INIT;

void kova_core_lock_domain(void) {
    while (atomic_flag_test_and_set_explicit(&kova_domain_gate, memory_order_acquire)) {}
}

void kova_core_unlock_domain(void) { atomic_flag_clear_explicit(&kova_domain_gate, memory_order_release); }

bool kova_core_slot_cleanup_matches(const keel_cleanup_node_t* node, keel_cleanup_fn_t callback) {
    return node->fn == callback;
}

static void kova_core_free_cap_slot(keel_scoped_slot_t* slot) { free(slot); }

void kova_core_mark_heap_cap_slot(keel_scoped_slot_t* slot) { slot->dispose = kova_core_free_cap_slot; }

bool kova_core_is_heap_cap_slot(const keel_scoped_slot_t* slot) { return slot->dispose == kova_core_free_cap_slot; }

typedef struct {
    _Atomic uint64_t owner;
    _Atomic uint32_t state;
    keel_fatal_packet_t packet;
} kova_fatal_storage_t;

_Static_assert(offsetof(kova_fatal_storage_t, state) == 8 &&
               offsetof(kova_fatal_storage_t, packet) == 16,
               "fatal storage ABI used by runtime/core/fatal.kova");
static kova_fatal_storage_t kova_fatal_storage;

void* kova_core_fatal_storage(void) { return &kova_fatal_storage; }

uint64_t kova_core_os_thread_id(void) {
    keel_os_thread_id_t id = keel_os_thread_id();
    uint64_t bits = 0;
    _Static_assert(sizeof(id) <= sizeof(bits), "unsupported OS thread ID width");
    memcpy(&bits, &id, sizeof(id));
    return bits;
}

void kova_core_fatal_pause(void) {
#if defined(_WIN32)
    Sleep(1);
#else
    nanosleep(&(struct timespec){.tv_nsec = 1000000}, NULL);
#endif
}

void kova_core_publish_fatal(uint32_t kind, uint64_t task_id) {
#if defined(__linux__)
    if (keel_obs_record_process_fatal) keel_obs_record_process_fatal(kind, task_id);
#else
    (void)kind;
    (void)task_id;
#endif
}

typedef struct { char bytes[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE]; } kova_build_id_t;

kova_build_id_t kova_core_build_id(void) {
    keel_debug_image_record_t images[KEEL_CRASH_MAX_IMAGES];
    size_t count = keel_debug_snapshot_images(images, KEEL_CRASH_MAX_IMAGES);
    kova_build_id_t result = {0};
    for (size_t i = 0; i < count; ++i) {
        if (!(images[i].flags & KEEL_DEBUG_IMAGE_MAIN)) continue;
        const char* id = images[i].build_id;
        size_t len = strspn(id, "0123456789abcdefABCDEF");
        if (id[len] == 0) memcpy(result.bytes, id, len + 1);
        break;
    }
    return result;
}

const char* kova_core_empty_cstr(void) { return ""; }

typedef bool (*kova_shrink_work_t)(intptr_t, uintptr_t, intptr_t, uint64_t, uint64_t, intptr_t,
                                  bool, intptr_t);

bool kova_core_with_shrink_scratch(kova_shrink_work_t work, intptr_t initial, uintptr_t replay,
                                  intptr_t ctx, uint64_t invariant, uint64_t fail_site,
                                  intptr_t out, bool scalar) {
    struct {
        keel_sim_decision_log_t candidate;
        keel_sim_replay_outcome_t outcome;
        uintptr_t callback;
    } scratch;
    return work(initial, replay, ctx, invariant, fail_site, out, scalar, (intptr_t)&scratch);
}

static FILE* kova_core_open_env_output(const char* name, const char* mode) {
#if defined(_WIN32)
    wchar_t* path = host_wide_env(name);
    wchar_t* wide_mode = host_wide(mode);
    FILE* stream = path && *path && wide_mode ? _wfopen(path, wide_mode) : NULL;
    free(wide_mode);
    free(path);
    return stream;
#else
    const char* path = getenv(name);
    return path && *path ? fopen(path, mode) : NULL;
#endif
}

void kova_core_append_evidence(const char* text) {
    FILE* evidence = kova_core_open_env_output("KEEL_TEST_EVIDENCE_OUT", "a");
    if (evidence) { fputs(text, evidence); fclose(evidence); }
}

FILE* kova_core_open_test_evidence(void) { return kova_core_open_env_output("KEEL_TEST_EVIDENCE_OUT", "a"); }
void kova_core_finish_test_evidence(FILE* evidence, const char* report) { if (report) fprintf(evidence, "{\"kind\":\"domain_audit\",\"report\":%s}\n", report); fclose(evidence); }

typedef struct {
    keel_alloc_track_entry_t allocation;
    const keel_domain_t* domain;
    uint32_t key;
} kova_track_slot_t;

typedef struct {
    _Atomic uint32_t mask;
    _Atomic uint32_t gate;
    size_t count;
    uint64_t dropped;
    uint64_t start;
    uint32_t generation;
    uint32_t missing;
    kova_track_slot_t slots[KEEL_ALLOC_TRACK_CAP];
} kova_track_storage_t;

typedef struct {
    _Atomic uint32_t mask;
    _Atomic uint32_t gate;
    size_t count;
    uint64_t dropped;
    uint64_t start;
    uint32_t generation;
    uint32_t missing;
} kova_track_header_t;

_Static_assert(offsetof(kova_track_storage_t, slots) == 40 && sizeof(kova_track_slot_t) == 88 &&
               offsetof(keel_alloc_track_entry_t, create_site_pcs) == 40,
               "allocation tracker ABI used by runtime/core/allocation.kova");
_Static_assert(sizeof(kova_track_header_t) == offsetof(kova_track_storage_t, slots),
               "allocation tracker fallback header ABI");
_Static_assert(sizeof(keel_test_domain_t) == 3168 && offsetof(keel_test_domain_t, domain) == 2632 &&
               offsetof(keel_test_domain_t, live_allocations) == 3136 &&
               offsetof(keel_context_frame_t, domain) == 8,
               "test domain ABI used by runtime/core/test_domain.kova");
static kova_track_header_t kova_track_drained_header;
static _Atomic size_t kova_track_live_storages;

/* Non-domain capture remains carrier-local. Domain capture uses a shared slot
 * so a chunk acquired on one carrier can be released on another carrier. */
static _Thread_local kova_track_storage_t* kova_track_state_ptr;
#define KOVA_TRACK_DRAINED ((kova_track_storage_t*)(uintptr_t)1)

#ifndef _WIN32
#ifndef PTHREAD_DESTRUCTOR_ITERATIONS
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif
static pthread_once_t kova_track_tls_once = PTHREAD_ONCE_INIT;
static pthread_key_t kova_track_tls_key;
static unsigned char kova_track_tls_tombstones[PTHREAD_DESTRUCTOR_ITERATIONS + 1];
static bool kova_track_tls_is_tombstone(const void* value) {
    uintptr_t addr = (uintptr_t)value;
    uintptr_t base = (uintptr_t)kova_track_tls_tombstones;
    return addr >= base && addr < base + sizeof(kova_track_tls_tombstones);
}
static void kova_track_tls_destroy(void* value);
static void kova_track_tls_init(void);
#endif

static kova_track_storage_t* kova_track_drained_storage(void) {
    return (kova_track_storage_t*)&kova_track_drained_header;
}

static void kova_track_free_storage(kova_track_storage_t* storage) {
    free(storage);
    atomic_fetch_sub_explicit(&kova_track_live_storages, 1, memory_order_relaxed);
}

size_t kova_core_track_live_storage_count(void) {
    return atomic_load_explicit(&kova_track_live_storages, memory_order_acquire);
}

void kova_core_track_thread_teardown(void) {
#ifndef _WIN32
    if (pthread_once(&kova_track_tls_once, kova_track_tls_init) != 0) abort();
    void* keyed = pthread_getspecific(kova_track_tls_key);
    if (pthread_setspecific(kova_track_tls_key, NULL) != 0) return;
    void* local = kova_track_state_ptr;
    kova_track_state_ptr = NULL;
    if (keyed == NULL && local != NULL && local != KOVA_TRACK_DRAINED) keyed = local;
    if (keyed == NULL || kova_track_tls_is_tombstone(keyed)) return;
    kova_track_free_storage((kova_track_storage_t*)keyed);
#else
    kova_track_storage_t* storage = kova_track_state_ptr;
    kova_track_state_ptr = NULL;
    if (storage == NULL || storage == KOVA_TRACK_DRAINED) return;
    kova_track_free_storage(storage);
#endif
}

#ifndef _WIN32
static void kova_track_tls_destroy(void* value) {
    if (kova_track_tls_is_tombstone(value)) {
        size_t index = (size_t)((const unsigned char*)value - kova_track_tls_tombstones);
        if (index + 1 < sizeof(kova_track_tls_tombstones) &&
            pthread_setspecific(kova_track_tls_key, &kova_track_tls_tombstones[index + 1]) != 0) {
            abort();
        }
        return;
    }
    kova_track_storage_t* storage = value;
    if (storage == NULL) return;
#if !defined(__APPLE__)
    if (kova_track_state_ptr == storage) kova_track_state_ptr = KOVA_TRACK_DRAINED;
#endif
    if (pthread_setspecific(kova_track_tls_key, &kova_track_tls_tombstones[0]) != 0) {
        abort();
    }
#if defined(__APPLE__)
    /* Darwin frees compiler TLS before pthread-key destructors. */
#endif
    kova_track_free_storage(storage);
}

static void kova_track_tls_init(void) {
    if (pthread_key_create(&kova_track_tls_key, kova_track_tls_destroy) != 0) abort();
}
#else
static void NTAPI kova_track_tls_detach(PVOID module, DWORD reason, PVOID reserved) {
    (void)module;
    (void)reserved;
    if (reason == DLL_THREAD_DETACH || reason == DLL_PROCESS_DETACH) {
        kova_track_storage_t* storage = kova_track_state_ptr;
        if (storage == NULL || storage == KOVA_TRACK_DRAINED) return;
        kova_track_state_ptr = KOVA_TRACK_DRAINED;
        kova_track_free_storage(storage);
    }
}
#ifdef _MSC_VER
#pragma section(".CRT$XLD", long, read)
#ifdef _WIN64
#pragma comment(linker, "/include:_tls_used")
#pragma comment(linker, "/include:kova_track_tls_callback")
#else
#pragma comment(linker, "/include:__tls_used")
#pragma comment(linker, "/include:_kova_track_tls_callback")
#endif
__declspec(allocate(".CRT$XLD")) PIMAGE_TLS_CALLBACK const kova_track_tls_callback =
    kova_track_tls_detach;
#else
PIMAGE_TLS_CALLBACK const kova_track_tls_callback __attribute__((section(".CRT$XLD"), used)) =
    kova_track_tls_detach;
#endif
#endif

static kova_track_storage_t* kova_track_local(void) {
#ifndef __APPLE__
    kova_track_storage_t* cached = kova_track_state_ptr;
    if (cached == KOVA_TRACK_DRAINED) return kova_track_drained_storage();
    if (cached != NULL) return cached;
#endif
#ifndef _WIN32
    if (pthread_once(&kova_track_tls_once, kova_track_tls_init) != 0) abort();
    void* keyed = pthread_getspecific(kova_track_tls_key);
    if (kova_track_tls_is_tombstone(keyed)) return kova_track_drained_storage();
    if (keyed != NULL) return (kova_track_storage_t*)keyed;
#endif
    kova_track_storage_t* storage = calloc(1, sizeof(*storage));
    if (storage == NULL) abort();
    atomic_fetch_add_explicit(&kova_track_live_storages, 1, memory_order_relaxed);
#ifndef _WIN32
    if (pthread_setspecific(kova_track_tls_key, storage) != 0) {
        kova_track_free_storage(storage);
        abort();
    }
#endif
#ifndef __APPLE__
    kova_track_state_ptr = storage;
#else
    (void)storage;
#endif
    return storage;
}
typedef struct kova_track_domain_slot {
    const void* domain;
    kova_track_storage_t storage;
} kova_track_domain_slot_t;
static kova_track_domain_slot_t** kova_track_domain_slots;
static size_t kova_track_domain_cap;
static _Atomic size_t kova_track_domain_count;
static atomic_flag kova_track_domains_gate = ATOMIC_FLAG_INIT;
static _Atomic uint32_t kova_test_alloc_gate;

void* kova_core_track_storage(void) { return kova_track_local(); }
void kova_core_track_domains_lock(void) {
    while (atomic_flag_test_and_set_explicit(&kova_track_domains_gate, memory_order_acquire)) {}
}
void kova_core_track_domains_unlock(void) {
    atomic_flag_clear_explicit(&kova_track_domains_gate, memory_order_release);
}
void* kova_core_track_storage_for_domain(intptr_t domain) {
    const void* key = (const void*)domain;
    size_t count = atomic_load_explicit(&kova_track_domain_count, memory_order_relaxed);
    for (size_t i = 0; i < count; ++i) {
        if (kova_track_domain_slots[i]->domain == key) return &kova_track_domain_slots[i]->storage;
    }
    if (count == kova_track_domain_cap) {
        size_t next_cap = kova_track_domain_cap ? kova_track_domain_cap * 2 : 8;
        if (next_cap < kova_track_domain_cap || next_cap > SIZE_MAX / sizeof(*kova_track_domain_slots)) {
            return kova_track_local();
        }
        kova_track_domain_slot_t** grown =
            realloc(kova_track_domain_slots, next_cap * sizeof(*kova_track_domain_slots));
        if (grown == NULL) return kova_track_local();
        kova_track_domain_slots = grown;
        kova_track_domain_cap = next_cap;
    }
    kova_track_domain_slot_t* slot = calloc(1, sizeof(*slot));
    if (slot == NULL) return kova_track_local();
    slot->domain = key;
    kova_track_domain_slots[count] = slot;
    atomic_store_explicit(&kova_track_domain_count, count + 1, memory_order_release);
    return &slot->storage;
}
void kova_core_release_track_storage_for_domain(intptr_t domain) {
    const void* key = (const void*)domain;
    kova_track_domain_slot_t* removed = NULL;
    kova_core_track_domains_lock();
    size_t count = atomic_load_explicit(&kova_track_domain_count, memory_order_relaxed);
    for (size_t i = 0; i < count; ++i) {
        if (kova_track_domain_slots[i]->domain == key) {
            removed = kova_track_domain_slots[i];
            kova_track_domain_slots[i] = kova_track_domain_slots[count - 1];
            kova_track_domain_slots[count - 1] = NULL;
            atomic_store_explicit(&kova_track_domain_count, count - 1, memory_order_release);
            break;
        }
    }
    kova_core_track_domains_unlock();
    if (removed != NULL) {
        uint32_t expected = 0;
        while (!atomic_compare_exchange_weak_explicit(
            &removed->storage.gate, &expected, 1, memory_order_acquire, memory_order_relaxed)) {
            expected = 0;
        }
        atomic_store_explicit(&removed->storage.gate, 0, memory_order_release);
        free(removed);
    }
}
int64_t kova_core_track_domain_storage_count(void) {
    return (int64_t)atomic_load_explicit(&kova_track_domain_count, memory_order_acquire);
}
void* kova_core_track_domain_storage_at(int64_t index) {
    size_t count = atomic_load_explicit(&kova_track_domain_count, memory_order_relaxed);
    if (index < 0 || (size_t)index >= count) return NULL;
    return &kova_track_domain_slots[(size_t)index]->storage;
}
void* kova_core_test_alloc_gate(void) { return &kova_test_alloc_gate; }

void kova_core_capture_allocation_pcs(uintptr_t* output) {
#if defined(_WIN32)
    void* pcs[KEEL_ALLOC_TRACK_MAX_PCS];
    unsigned count = CaptureStackBackTrace(1, KEEL_ALLOC_TRACK_MAX_PCS, pcs, NULL);
#else
    uint64_t pcs[KEEL_ALLOC_TRACK_MAX_PCS];
    size_t count = keel_debug_capture_pcs(pcs, KEEL_ALLOC_TRACK_MAX_PCS);
#endif
    for (size_t i = 0; i < count; ++i) output[i] = (uintptr_t)pcs[i];
}

size_t kova_core_scheduler_active(keel_ws_sched_t* scheduler) { return keel_ws_sched_stats(scheduler).active_tasks; }

size_t kova_core_scheduler_stacks(keel_ws_sched_t* scheduler) {
    (void)scheduler;
    return 0; /* Test-domain reports count private stacks. */
}

void* kova_core_system_alloc(keel_layout_t layout, keel_alloc_err_t* error) {
    keel_allocator_t inner = keel_system_allocator();
    return inner.alloc(inner.ctx, layout, error);
}

bool kova_core_system_resize(void* ptr, size_t old_size, size_t align, size_t new_size) {
    keel_allocator_t inner = keel_system_allocator();
    return inner.try_resize(inner.ctx, ptr, old_size, align, new_size);
}

void* kova_core_system_realloc(void* ptr, size_t old_size, size_t align, size_t new_size,
                              keel_alloc_err_t* error) {
    keel_allocator_t inner = keel_system_allocator();
    return inner.realloc(inner.ctx, ptr, old_size, align, new_size, error);
}

void kova_core_system_free(void* ptr, size_t size, size_t align) {
    keel_allocator_t inner = keel_system_allocator();
    inner.free(inner.ctx, ptr, size, align);
}

extern void* kova_core_test_alloc(void*, keel_layout_t, keel_alloc_err_t*);
extern bool kova_core_test_resize(void*, void*, size_t, size_t, size_t);
extern void* kova_core_test_realloc(void*, void*, size_t, size_t, size_t, keel_alloc_err_t*);
extern void kova_core_test_free(void*, void*, size_t, size_t);

keel_allocator_t kova_core_make_test_allocator(keel_test_domain_t* td) {
    return (keel_allocator_t){td, kova_core_test_alloc, kova_core_test_resize,
                              kova_core_test_realloc, kova_core_test_free};
}

static _Atomic uint32_t kova_probe_hits;

void* kova_core_probe_counter(void) { return &kova_probe_hits; }

FILE* kova_core_open_probe(void) { return kova_core_open_env_output("KEEL_EPHEMERAL_PROBE_OUT", "ab"); }

void kova_core_write_probe(FILE* output, keel_ephemeral_probe_hit_t hit) {
    (void)fwrite(&hit, sizeof(hit), 1, output);
    fclose(output);
}

int64_t kova_core_volatile_i64(int64_t value) {
    volatile int64_t sink = value;
    return sink;
}

typedef bool (*kova_fuzz_work_t)(uint64_t, size_t, intptr_t, intptr_t, intptr_t, intptr_t);

bool kova_core_with_fuzz_scratch(kova_fuzz_work_t work, uint64_t seed, size_t iterations,
                                 keel_fuzz_target_fn target, uint64_t* failing) {
    keel_test_domain_t domain;
    uint8_t buffer[32];
    return work(seed, iterations, (intptr_t)&target, (intptr_t)failing,
                (intptr_t)&domain, (intptr_t)buffer);
}

/* A trap resumes the live isolation caller at the instruction after its save.
 * Keep the return address out of the x86 stack slot that later calls reuse. */
#if defined(_WIN32)
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs) {
    RtlRestoreContext(regs, NULL);
    abort();
}
#elif defined(__x86_64__)
_Static_assert(offsetof(keel_trap_regs_t, pc) == 56, "SysV trap PC offset");
_Static_assert(offsetof(keel_trap_regs_t, mxcsr) == 64, "SysV trap MXCSR offset");
_Static_assert(offsetof(keel_trap_regs_t, x87_control) == 68, "SysV trap x87 offset");

__attribute__((noinline, naked))
int keel_trap_save_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "leaq 8(%rsp), %rax\n\t"
        "movq %rax, 0(%rdi)\n\t"
        "movq %rbx, 8(%rdi)\n\t"
        "movq %rbp, 16(%rdi)\n\t"
        "movq %r12, 24(%rdi)\n\t"
        "movq %r13, 32(%rdi)\n\t"
        "movq %r14, 40(%rdi)\n\t"
        "movq %r15, 48(%rdi)\n\t"
        "movq (%rsp), %rax\n\t"
        "movq %rax, 56(%rdi)\n\t"
        "stmxcsr 64(%rdi)\n\t"
        "fnstcw 68(%rdi)\n\t"
        "xorl %eax, %eax\n\t"
        "ret\n\t");
}

__attribute__((noinline, naked))
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "ldmxcsr 64(%rdi)\n\t"
        "fldcw 68(%rdi)\n\t"
        "movq 0(%rdi), %rsp\n\t"
        "movq 8(%rdi), %rbx\n\t"
        "movq 16(%rdi), %rbp\n\t"
        "movq 24(%rdi), %r12\n\t"
        "movq 32(%rdi), %r13\n\t"
        "movq 40(%rdi), %r14\n\t"
        "movq 48(%rdi), %r15\n\t"
        "movl $1, %eax\n\t"
        "jmp *56(%rdi)\n\t");
}
#else
_Static_assert(offsetof(keel_trap_regs_t, fpcr) == 168, "AAPCS64 trap FPCR offset");
_Static_assert(offsetof(keel_trap_regs_t, fpsr) == 176, "AAPCS64 trap FPSR offset");

__attribute__((noinline, naked))
int keel_trap_save_regs(keel_trap_regs_t* regs __attribute__((unused))) {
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
        "mrs x9, fpcr\n\t"
        "mrs x10, fpsr\n\t"
        "stp x9, x10, [x0, #168]\n\t"
        "mov w0, #0\n\t"
        "ret\n\t");
}

__attribute__((noinline, naked))
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "ldp x9, x10, [x0, #168]\n\t"
        "msr fpcr, x9\n\t"
        "msr fpsr, x10\n\t"
        "ldp x19, x20, [x0, #0]\n\t"
        "ldp x21, x22, [x0, #16]\n\t"
        "ldp x23, x24, [x0, #32]\n\t"
        "ldp x25, x26, [x0, #48]\n\t"
        "ldp x27, x28, [x0, #64]\n\t"
        "ldp x29, x30, [x0, #80]\n\t"
        "ldr x9, [x0, #96]\n\t"
        "mov sp, x9\n\t"
        "ldp d8, d9, [x0, #104]\n\t"
        "ldp d10, d11, [x0, #120]\n\t"
        "ldp d12, d13, [x0, #136]\n\t"
        "ldp d14, d15, [x0, #152]\n\t"
        "mov w0, #1\n\t"
        "ret\n\t");
}
#endif

typedef struct {
    uintptr_t prev;
    uintptr_t pc;
} keel_trap_fp_record_t;

static uintptr_t trap_raw_pc(uintptr_t pc) {
#if defined(__arm64e__)
    return (uintptr_t)__builtin_ptrauth_strip((void*)pc, 0);
#else
    return pc;
#endif
}

static bool trap_read_frame(uintptr_t fp, uintptr_t low, uintptr_t high,
                            keel_trap_fp_record_t* record) {
    if (fp < low || fp % _Alignof(keel_trap_fp_record_t)) return false;
    if (high) {
        if (fp > high || high - fp < sizeof(*record)) return false;
        memcpy(record, (const void*)fp, sizeof(*record));
        return true;
    }
#if defined(__linux__)
    struct iovec local = {record, sizeof(*record)};
    struct iovec remote = {(void*)fp, sizeof(*record)};
    return syscall(SYS_process_vm_readv, getpid(), &local, 1UL, &remote, 1UL, 0UL) ==
           (ssize_t)sizeof(*record);
#else
    return false;
#endif
}

void keel_trap_capture_pcs(keel_trap_info_t* info, uintptr_t fp, uintptr_t pc) {
    const size_t capacity = sizeof(info->pcs) / sizeof(info->pcs[0]);
    if (info->pc_count >= capacity) return;
    if (pc) info->pcs[info->pc_count++] = trap_raw_pc(pc);
    if (!fp) return;

    keel_trap_fp_record_t record;
    uintptr_t low = 0, high = 0;
#if defined(__GNUC__) || defined(__clang__)
    uintptr_t active_stack = (uintptr_t)__builtin_frame_address(0);
#elif defined(_MSC_VER)
    uintptr_t active_stack = (uintptr_t)_AddressOfReturnAddress();
#else
    uintptr_t active_stack = (uintptr_t)&record;
#endif
#if defined(__APPLE__)
    pthread_t self = pthread_self();
    high = (uintptr_t)pthread_get_stackaddr_np(self);
    low = high - pthread_get_stacksize_np(self);
    if (active_stack < low || active_stack >= high) low = high = 0;
#elif defined(_WIN32)
    const NT_TIB* tib = (const NT_TIB*)NtCurrentTeb();
    low = (uintptr_t)tib->StackLimit;
    high = (uintptr_t)tib->StackBase;
#endif
    if (active_stack > low) low = active_stack;
    if (!trap_read_frame(fp, low, high, &record)) return;
    while (info->pc_count < capacity) {
        uintptr_t next = record.prev;
        if (next <= fp || next - fp > 512u * 1024u) break;
        if (!trap_read_frame(next, low, high, &record) || !record.pc) break;
        info->pcs[info->pc_count++] = trap_raw_pc(record.pc);
        fp = next;
    }
}
