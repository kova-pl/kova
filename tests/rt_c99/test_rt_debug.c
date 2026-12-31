/*
 * Assertion map for tests/test_rt_debug.cpp. Match each require by its
 * diagnostic string, including those in callbacks. The offline DWARF
 * assertion now expects test_rt_debug.c.
 *
 * The original named tests and callbacks keep their names. The cold-thread
 * lambda is capture_cold_thread, the legacy try-call lambda is
 * legacy_trap_body, and the stackless fault lambda is signal_on_stackless_worker.
 * The three run_competing_crashes template instances map to
 * run_signal_vs_signal, run_signal_vs_trap and run_trap_vs_signal, in order.
 * Their contender lambda is contend_for_crash_packet.
 *
 * The two static_assert checks map to evidence_frame_size_is_16 and
 * wire_v2_size_is_4740. The lock-free assertion maps to the preprocessor
 * check beside split_crash_write.
 *
 * stop_allocation_watch replaces the allocation watch destructor. Scheduler
 * shutdown, domain restoration, fatal reset, evidence popping, child reaping
 * and crash-file removal stay at their original test sites.
 */

#if !defined(_WIN32)
#if defined(__APPLE__)
#ifndef _DARWIN_C_SOURCE
#define _DARWIN_C_SOURCE 1
#endif
#elif !defined(_XOPEN_SOURCE)
#define _XOPEN_SOURCE 700
#endif
#endif

#include "kova/runtime/rt_debug.h"
/* The runtime's private ABI header uses C11 declarations. Keep its actual
 * types and layout while checking the test itself in strict C99 mode. */
#if defined(__clang__) && __STDC_VERSION__ < 201112L
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#pragma clang diagnostic ignored "-Wtypedef-redefinition"
#elif defined(__GNUC__) && __STDC_VERSION__ < 201112L
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "kova/runtime/rt_internal.h"
#if defined(__clang__) && __STDC_VERSION__ < 201112L
#pragma clang diagnostic pop
#elif defined(__GNUC__) && __STDC_VERSION__ < 201112L
#pragma GCC diagnostic pop
#endif
#include "kova/runtime/rt_stackless.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <pthread.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif

#if !defined(_WIN32)
/* The interposed write also runs inside a signal handler. Its state must
 * use lock-free operations, including on the short-write path. */
#if !defined(__GCC_ATOMIC_INT_LOCK_FREE) || __GCC_ATOMIC_INT_LOCK_FREE != 2
#error "The crash write test requires lock-free unsigned atomics"
#endif
enum {
    SPLIT_ARMED = 1,
    SPLIT_FIRST_HALF_WRITTEN,
    SPLIT_CONTENDER_READY,
};
static unsigned split_crash_write;

// Force the runtime's packet write to make partial progress while a second
// thread enters a crash path. writev and nanosleep are signal-safe.
ssize_t write(int fd, const void* bytes, size_t size) {
    const bool packet = size == KEEL_CRASH_PACKET_V2_WIRE_SIZE ||
                        size == KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE;
    if (packet && __atomic_load_n(&split_crash_write, __ATOMIC_ACQUIRE) == SPLIT_ARMED) {
        struct iovec first = {(void*)bytes, size / 2};
        const ssize_t written = writev(fd, &first, 1);
        __atomic_store_n(&split_crash_write, SPLIT_FIRST_HALF_WRITTEN, __ATOMIC_RELEASE);
        const struct timespec pause = {0, 1000000};
        while (__atomic_load_n(&split_crash_write, __ATOMIC_ACQUIRE) != SPLIT_CONTENDER_READY)
            nanosleep(&pause, NULL);
        const struct timespec deadline = {0, 100000000};
        nanosleep(&deadline, NULL);
        return written;
    }
    struct iovec whole = {(void*)bytes, size};
    return writev(fd, &whole, 1);
}
#endif

#if defined(__APPLE__) || defined(__GLIBC__)
static keel_os_thread_id_t allocation_watch;
static unsigned allocations;

static void note_allocation(void) {
    const keel_os_thread_id_t watched = __atomic_load_n(&allocation_watch, __ATOMIC_RELAXED);
    if (watched && keel_os_thread_is_current(watched)) {
        __atomic_fetch_add(&allocations, 1, __ATOMIC_RELAXED);
    }
}
#endif

#if defined(__APPLE__)
typedef void (*malloc_logger_fn)(uint32_t, uintptr_t, uintptr_t, uintptr_t, uintptr_t, uint32_t);
extern malloc_logger_fn malloc_logger;

static void log_allocation(uint32_t type, uintptr_t arg1, uintptr_t arg2,
                           uintptr_t arg3, uintptr_t result, uint32_t hot_frames) {
    (void)arg1;
    (void)arg2;
    (void)arg3;
    (void)result;
    (void)hot_frames;
    if (type & 2u) note_allocation(); // libmalloc's allocation event bit
}
#elif defined(__GLIBC__)
extern void* __libc_malloc(size_t);
extern void* __libc_calloc(size_t, size_t);
extern void* __libc_realloc(void*, size_t);

void* malloc(size_t size) {
    note_allocation();
    return __libc_malloc(size);
}

void* calloc(size_t count, size_t size) {
    note_allocation();
    return __libc_calloc(count, size);
}

void* realloc(void* ptr, size_t size) {
    note_allocation();
    return __libc_realloc(ptr, size);
}
#endif

static void require(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "rt_debug: %s\n", message);
    abort();
}

#if defined(__APPLE__) || defined(__linux__)
/* Private ELF helpers from rt_debug.c, also exercised on Mach-O hosts. */
typedef struct {
    uint64_t offset;
    uint64_t vaddr;
    uint64_t filesz;
    uint64_t memsz;
} elf_file_mapping_t;

extern const uint8_t* keel_debug_elf_note_data(uintptr_t slide, const elf_file_mapping_t* note,
                                              const elf_file_mapping_t* load, bool readable);
extern bool keel_debug_elf_phdr_load_bias(uintptr_t phdr_addr, uint64_t phoff, size_t phnum,
                                         size_t phent, const elf_file_mapping_t* load,
                                         uintptr_t* slide);
extern void keel_debug_elf_note_build_id(const uint8_t* note, size_t remaining,
                                        uint64_t segment_align,
                                        char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE]);

static void test_elf_note_mapping(void) {
    uint8_t mapped[64] = {0};
    const uintptr_t slide = (uintptr_t)mapped - 0x2000;
    const elf_file_mapping_t load = {0x1000, 0x2000, sizeof(mapped), 0x1000};
    elf_file_mapping_t note = {0x1010, 0x2010, 16, 16};
    require(keel_debug_elf_note_data(slide, &note, &load, true) == mapped + 16,
            "readable file-backed ELF note was skipped");
    note.memsz = load.memsz - (note.vaddr - load.vaddr);
    require(keel_debug_elf_note_data(slide, &note, &load, true) == mapped + 16,
            "ELF note ending at the load's virtual boundary was skipped");
    ++note.memsz;
    require(!keel_debug_elf_note_data(slide, &note, &load, true),
            "ELF note extended beyond the load's virtual range");
    note.memsz = note.filesz;
    require(!keel_debug_elf_note_data(slide, &note, &load, false),
            "ELF note was accepted in an unreadable load");
    note.vaddr = 0x2020;
    require(!keel_debug_elf_note_data(slide, &note, &load, true),
            "ELF note was accepted with a different file-to-memory translation");
    note = (elf_file_mapping_t){0x1038, 0x2038, 16, 16};
    require(!keel_debug_elf_note_data(slide, &note, &load, true),
            "ELF note extended beyond the file-backed portion of the load");
    note = (elf_file_mapping_t){0x3000, 0x4000, 16, 16};
    require(!keel_debug_elf_note_data(slide, &note, &load, true),
            "ELF note outside the load was accepted");
    note = (elf_file_mapping_t){0x1010, 0x2010, 16, 0};
    require(!keel_debug_elf_note_data(slide, &note, &load, true),
            "file-only ELF note was accepted");
    note.memsz = note.filesz;
    require(!keel_debug_elf_note_data(UINTPTR_MAX - 0x2018, &note, &load, true),
            "ELF note address range wrapped");
}

static void test_elf_phdr_load_bias(void) {
    const elf_file_mapping_t header_load = {0, 0x10000, 0x1000, 0x1000};
    elf_file_mapping_t table_load = {0x1000, 0x30000, 0x200, 0x400};
    const uint64_t phoff = 0x1040;
    const size_t phnum = 3, phent = 56;
    const uintptr_t expected_slide = 0x500000;
    const uintptr_t phdr_addr = expected_slide + 0x30040;
    uintptr_t slide;

    require(!keel_debug_elf_phdr_load_bias(phdr_addr, phoff, phnum, phent, &header_load, &slide),
            "ELF header load was accepted for a separately mapped program-header table");
    require(keel_debug_elf_phdr_load_bias(phdr_addr, phoff, phnum, phent, &table_load, &slide) &&
                slide == expected_slide,
            "separate ELF program-header load produced the wrong load bias");
    require(!keel_debug_elf_phdr_load_bias(0x3003f, phoff, phnum, phent, &table_load, &slide),
            "ELF program-header load bias underflowed");
    require(!keel_debug_elf_phdr_load_bias(phdr_addr, phoff, SIZE_MAX, phent, &table_load, &slide),
            "ELF program-header table size wrapped");
    table_load.filesz = 0x80;
    require(!keel_debug_elf_phdr_load_bias(phdr_addr, phoff, phnum, phent, &table_load, &slide),
            "ELF program-header table extended beyond the file-backed portion of the load");
}

static void test_elf_note_alignment(void) {
    const uint32_t first_header[] = {4, 4, 1};
    const uint32_t build_id_header[] = {4, 20, 3}; /* NT_GNU_BUILD_ID */
    const uint8_t digest[] = {
        0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09,
        0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f, 0x10, 0x11, 0x12, 0x13,
    };
    const char* expected = "000102030405060708090a0b0c0d0e0f10111213";
    uint8_t notes[64] = {0};
    memcpy(notes, first_header, sizeof(first_header));
    memcpy(notes + 12, "GNU", 4);
    memcpy(notes + 16, "data", 4);
    memcpy(notes + 24, build_id_header, sizeof(build_id_header));
    memcpy(notes + 36, "GNU", 4);
    memcpy(notes + 40, digest, sizeof(digest));

    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE] = {0};
    keel_debug_elf_note_build_id(notes, sizeof(notes), 8, build_id);
    require(strcmp(build_id, expected) == 0, "8-byte-aligned GNU build ID was missed");

    const uint64_t alignments[] = {0, 1, 4};
    for (size_t index = 0; index < sizeof(alignments) / sizeof(alignments[0]); ++index) {
        build_id[0] = '\0';
        keel_debug_elf_note_build_id(notes + 24, 36, alignments[index], build_id);
        require(strcmp(build_id, expected) == 0, "4-byte ELF note layout did not parse a build ID");
    }

    build_id[0] = '\0';
    keel_debug_elf_note_build_id(notes + 24, 36, 3, build_id);
    require(!build_id[0], "ELF note with 3-byte alignment was accepted");
    keel_debug_elf_note_build_id(notes, sizeof(notes), 16, build_id);
    require(!build_id[0], "unsupported ELF note alignment was accepted");
    keel_debug_elf_note_build_id(notes, 59, 8, build_id);
    require(!build_id[0], "truncated GNU build ID was accepted");

    const uint32_t oversized = UINT32_MAX;
    memcpy(notes + 24, &oversized, sizeof(oversized));
    keel_debug_elf_note_build_id(notes, sizeof(notes), 8, build_id);
    require(!build_id[0], "oversized ELF note name was accepted");
}
#endif

#if defined(__APPLE__) || defined(__GLIBC__)
typedef struct {
#if defined(__APPLE__)
    malloc_logger_fn previous;
#else
    unsigned unused;
#endif
} allocation_watch_t;

static allocation_watch_t start_allocation_watch(void) {
    allocation_watch_t watch = {0};
#if defined(__APPLE__)
    watch.previous = malloc_logger;
    malloc_logger = log_allocation;
#endif
    __atomic_store_n(&allocations, 0, __ATOMIC_RELAXED);
    __atomic_store_n(&allocation_watch, keel_os_thread_id(), __ATOMIC_RELAXED);
    return watch;
}

static void stop_allocation_watch(allocation_watch_t watch) {
    __atomic_store_n(&allocation_watch, 0, __ATOMIC_RELAXED);
#if defined(__APPLE__)
    malloc_logger = watch.previous;
#else
    (void)watch;
#endif
}

static void verify_allocation_watch(void) {
    allocation_watch_t watch = start_allocation_watch();
    void* (*volatile allocate)(size_t) = malloc;
    void* ptr = allocate(64);
    require(ptr && __atomic_load_n(&allocations, __ATOMIC_RELAXED) > 0,
            "allocation watch did not observe a real allocation");
    free(ptr);
    stop_allocation_watch(watch);
}
#endif

typedef struct {
    unsigned calls;
    keel_trap_kind_t kind;
} trap_policy_probe_t;

static keel_trap_decision_t inspect_trap(void* arg, const keel_trap_info_t* info, bool holding_lock) {
    trap_policy_probe_t* probe = arg;
    require(!holding_lock && !info->holding_shared_lock, "unexpected write lock in TrapInfo");
    require(info->pc_count > 0 && info->pc_count <= 8, "missing or oversized TrapInfo PC snapshot");
    ++probe->calls;
    probe->kind = info->kind;
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static int64_t trap_from_local_message(void* arg) {
    (void)arg;
    char msg[] = "typed quota trap";
    keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, msg);
    return -1;
}

static int64_t legacy_trap_body(void* ctx) {
    require(*(int64_t*)ctx == 0, "legacy trap flag was uninitialized in the body");
    return 41;
}

static void test_legacy_trap_out_parameter(void) {
    int64_t trapped = -1;
    require(keel_rt_trap_try_call(legacy_trap_body, &trapped, NULL, NULL, &trapped) == 41 &&
                trapped == 0,
            "legacy try-call did not return its body's value");
}

static void test_typed_fatal_packet(const keel_trap_info_t* info) {
    require(keel_rt_record_fatal_trap("QuotaExceeded", info, 17, 23),
            "could not publish typed fatal packet");
    const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet();
    require(packet && packet->trap_kind == info->kind && packet->pc_count == info->pc_count &&
            packet->domain_id == 17 && packet->task_id == 23 &&
            memcmp(packet->pcs, info->pcs, sizeof(info->pcs)) == 0 &&
            strcmp(packet->message, info->message) == 0, "typed fatal packet lost TrapInfo data");
    require(!keel_rt_record_fatal_packet("RuntimeTrap", "second", 0, 0),
            "second fatal packet overwrote first trap");
    keel_rt_mark_fatal_emitted();
    keel_rt_reset_fatal_packet_for_test();
}

static void test_trap_info(void) {
    trap_policy_probe_t probe = {0};
    keel_trap_info_t info = {0};
#if defined(__APPLE__) || defined(__GLIBC__)
    allocation_watch_t watch = start_allocation_watch();
#endif
    require(!keel_rt_isolate_call(trap_from_local_message, NULL, inspect_trap, &probe, NULL, &info),
            "typed trap was not isolated");
    require(probe.calls == 1 && probe.kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED &&
            info.kind == probe.kind && strcmp(info.message, "typed quota trap") == 0,
            "typed trap packet did not survive recovery");
    test_typed_fatal_packet(&info);

    // A synthetic frame chain on this thread's actual stack exercises the
    // capacity limit even when the optimizer omits callers' frame pointers.
    struct frame { uintptr_t prev, pc; };
    struct frame chain[12] = {{0}};
    for (size_t i = 0; i < 11; ++i) {
        chain[i].prev = (uintptr_t)&chain[i + 1];
        chain[i].pc = 0x100 + i;
    }
    keel_trap_info_t bounded = {0};
    keel_trap_capture_pcs(&bounded, (uintptr_t)chain, 0xff);
    require(bounded.pc_count == 8 && bounded.pcs[0] == 0xff && bounded.pcs[7] == 0x107,
            "frame-pointer capture did not stop at eight PCs");
    chain[0].prev = UINTPTR_MAX;
    bounded = (keel_trap_info_t){0};
    keel_trap_capture_pcs(&bounded, (uintptr_t)chain, 0xff);
    require(bounded.pc_count == 1, "frame-pointer capture followed a corrupt link");
    const uintptr_t invalid_frames[] = {0, 8, UINTPTR_MAX};
    for (size_t i = 0; i < sizeof(invalid_frames) / sizeof(invalid_frames[0]); ++i) {
        bounded = (keel_trap_info_t){0};
        keel_trap_capture_pcs(&bounded, invalid_frames[i], 0xff);
        require(bounded.pc_count == 1, "frame-pointer capture did not handle an invalid frame");
    }
#if defined(__APPLE__) || defined(__GLIBC__)
    require(__atomic_load_n(&allocations, __ATOMIC_RELAXED) == 0, "TrapInfo capture allocated memory");
    stop_allocation_watch(watch);
#endif
}

typedef struct {
    keel_evidence_frame_t frame;
    keel_cleanup_node_t cleanup;
} evidence_binding_t;

typedef char evidence_frame_size_is_16[sizeof(keel_evidence_frame_t) == 16 ? 1 : -1];

typedef struct {
    trap_policy_probe_t inner;
    int inner_value;
    int outer_value;
} evidence_probe_t;

static int64_t trap_with_evidence(void* arg) {
    evidence_probe_t* probe = arg;
    evidence_binding_t mem, err, task, ctx, nested;
    keel_error_manager_t manager = {inspect_trap, &probe->inner};
    keel_ctx_evidence_t entry = {7, &probe->inner_value};
    keel_evidence_mem_push(&mem.frame, &mem.cleanup, &probe->inner_value);
    keel_evidence_err_push(&err.frame, &err.cleanup, &manager);
    keel_evidence_task_push(&task.frame, &task.cleanup, &probe->inner_value);
    keel_evidence_ctx_push(&ctx.frame, &ctx.cleanup, &entry);
    keel_ctx_evidence_t nested_entry = {8, &probe->inner_value};
    keel_evidence_ctx_push(&nested.frame, &nested.cleanup, &nested_entry);
    keel_mem_push(NULL);
    require(!keel_mem_current() && keel_evidence_task_current() == &probe->inner_value &&
            keel_evidence_manager_get(7) == &probe->inner_value && keel_evidence_manager_get(8) == &probe->inner_value,
            "inner evidence did not shadow the outer scope");
    return trap_from_local_message(NULL);
}

static void test_evidence_frames(void) {
    enum { depth = 192 };
    evidence_binding_t mem[depth], err[depth], task[depth], ctx[depth];
    keel_ctx_evidence_t entries[depth];
    unsigned value = 1;
    evidence_probe_t probe = {.inner_value = 2, .outer_value = 1};
    keel_cleanup_node_t* original = keel_cleanup_top();
#if defined(__APPLE__) || defined(__GLIBC__)
    allocation_watch_t watch = start_allocation_watch();
#endif
    for (unsigned repeat = 0; repeat < 3; ++repeat) {
        for (unsigned i = 0; i < depth; ++i) {
            entries[i] = (keel_ctx_evidence_t){1 + i % 11, &value};
            keel_evidence_mem_push(&mem[i].frame, &mem[i].cleanup, &value);
            keel_evidence_err_push(&err[i].frame, &err[i].cleanup, NULL);
            keel_evidence_task_push(&task[i].frame, &task[i].cleanup, &value);
            keel_evidence_ctx_push(&ctx[i].frame, &ctx[i].cleanup, &entries[i]);
        }
        require(keel_mem_current() == &value && keel_evidence_manager_get(1) == &value &&
                keel_evidence_task_current() == &value, "deep stack evidence lookup failed");
        for (unsigned i = depth; i-- > 0;) {
            keel_evidence_ctx_pop(&ctx[i].frame, &ctx[i].cleanup);
            keel_evidence_task_pop(&task[i].frame, &task[i].cleanup);
            keel_evidence_err_pop(&err[i].frame, &err[i].cleanup);
            keel_evidence_mem_pop(&mem[i].frame, &mem[i].cleanup);
        }
        for (unsigned i = 0; i < 128; ++i) keel_mem_push(&value);
        for (unsigned i = 0; i < 32; ++i) keel_err_mgr_push(NULL, NULL);
        require(keel_mem_current() == &value, "legacy memory lookup failed");
        for (unsigned i = 0; i < 32; ++i) keel_err_mgr_pop();
        for (unsigned i = 0; i < 128; ++i) keel_mem_pop();
    }

    keel_mem_push(&probe.outer_value);
    entries[0] = (keel_ctx_evidence_t){7, &probe.outer_value};
    keel_evidence_ctx_push(&ctx[0].frame, &ctx[0].cleanup, &entries[0]);
    keel_evidence_task_push(&task[0].frame, &task[0].cleanup, &probe.outer_value);
    keel_cleanup_node_t* outer = keel_cleanup_top();
    trap_policy_probe_t boundary = {0};
    keel_trap_info_t info = {0};
    require(!keel_rt_isolate_call(trap_with_evidence, &probe, inspect_trap, &boundary, NULL, &info) &&
            probe.inner.calls == 1 && boundary.calls == 0, "scoped ErrorManager did not decide");
    require(keel_cleanup_top() == outer && keel_mem_current() == &probe.outer_value &&
            keel_evidence_manager_get(7) == &probe.outer_value && !keel_evidence_manager_get(8) &&
            keel_evidence_task_current() == &probe.outer_value,
            "trap did not restore all outer evidence slots");
    keel_evidence_task_pop(&task[0].frame, &task[0].cleanup);
    keel_evidence_ctx_pop(&ctx[0].frame, &ctx[0].cleanup);
    keel_mem_pop();
    require(keel_cleanup_top() == original, "evidence left stale cleanup nodes");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(__atomic_load_n(&allocations, __ATOMIC_RELAXED) == 0, "evidence hot path allocated memory");
    stop_allocation_watch(watch);
#endif
}

static void check_packet(const keel_crash_packet_t* packet, keel_crash_carrier_kind_t carrier) {
    require(packet->magic == KEEL_CRASH_PACKET_MAGIC &&
            packet->version == KEEL_CRASH_PACKET_VERSION, "wrong packet header");
    require(packet->carrier_kind == carrier, "wrong carrier kind");
    require(packet->thread_id && packet->timestamp_ns && packet->module_base, "missing native metadata");
    require(packet->frame_count > 0 && packet->frame_count <= KEEL_CRASH_MAX_FRAMES, "missing PCs");
    for (size_t i = 0; i < packet->frame_count; ++i) require(packet->frames[i] != 0, "zero PC");
}

// Keep the capture's immediate caller recognizable in both symbols and DWARF.
// The volatile check also prevents a tail call from removing this frame.
void rt_debug_capture_site(keel_crash_packet_t* packet, const char* kind, const char* message);
void rt_debug_capture_site_v2(keel_crash_packet_v2_t* packet);

#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
void rt_debug_capture_site(keel_crash_packet_t* packet, const char* kind, const char* message) {
#if defined(__APPLE__) || defined(__GLIBC__)
    allocation_watch_t watch = start_allocation_watch();
#endif
    keel_debug_capture_packet(packet, kind, message);
    const volatile uint32_t* magic = &packet->magic;
    require(*magic == KEEL_CRASH_PACKET_MAGIC, "capture did not fill the packet");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(__atomic_load_n(&allocations, __ATOMIC_RELAXED) == 0, "capture allocated heap memory");
    stop_allocation_watch(watch);
#endif
}

#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
void rt_debug_capture_site_v2(keel_crash_packet_v2_t* packet) {
#if defined(__APPLE__) || defined(__GLIBC__)
    allocation_watch_t watch = start_allocation_watch();
#endif
    keel_debug_capture_packet_v2(packet, "VirtualTrap", "v2 crash");
    const volatile uint32_t* magic = &packet->magic;
    require(*magic == KEEL_CRASH_PACKET_MAGIC, "v2 capture did not fill the packet");
#if defined(__APPLE__) || defined(__GLIBC__)
    require(__atomic_load_n(&allocations, __ATOMIC_RELAXED) == 0, "v2 capture allocated heap memory");
    stop_allocation_watch(watch);
#endif
}

static void capture_virtual(void* arg) {
    keel_crash_packet_t* packet = arg;
    rt_debug_capture_site(packet, "VirtualTrap", "worker crash");
    const keel_current_carrier_t current = keel_current_carrier();
    require(packet->task_id == (uintptr_t)current.carrier, "wrong live task ID");
    keel_coro_yield();
    keel_crash_packet_t resumed = {0};
    rt_debug_capture_site(&resumed, NULL, NULL);
    require(resumed.task_id == packet->task_id && resumed.domain_id == packet->domain_id,
            "task identity changed across a yield");
}

typedef uint8_t wire_v1_t[KEEL_CRASH_PACKET_WIRE_SIZE];
typedef uint8_t wire_v2_t[KEEL_CRASH_PACKET_V2_WIRE_SIZE];

extern uint64_t keel_sim_cap_clock_now_ns(uint64_t chaos_handle);
extern uint64_t keel_sim_cap_rng_next_u64(uint64_t chaos_handle);
extern uint64_t kova_sim_chaos_cell_alloc(void);
extern void kova_sim_chaos_cell_release(uint64_t handle);

typedef struct {
    keel_sim_chaos_t* managed;
    unsigned done;
} managed_chaos_stress_t;

#if defined(_WIN32)
static DWORD WINAPI managed_chaos_reader_thread(void* arg) {
#else
static void* managed_chaos_reader_thread(void* arg) {
#endif
    managed_chaos_stress_t* ctx = (managed_chaos_stress_t*)arg;
    uint64_t iter = 0;
    while (!__atomic_load_n(&ctx->done, __ATOMIC_ACQUIRE)) {
        keel_sim_chaos_trace(ctx->managed, 1, iter, iter ^ 0x55u);
        (void)keel_sim_chaos_chance(ctx->managed, 500000);
        keel_sim_chaos_observe(ctx->managed, KEEL_SIM_CHAOS_TRACE, iter, 1);
        (void)keel_sim_chaos_replay_hash(ctx->managed);
        ++iter;
    }
#if defined(_WIN32)
    return 0;
#else
    return NULL;
#endif
}

static void test_sim_managed_init_concurrency(void) {
    keel_sim_chaos_t unmanaged;
    keel_sim_chaos_init(&unmanaged, 42);
    const uint64_t expected_hash = keel_sim_chaos_replay_hash(&unmanaged);

    const uint64_t handle = kova_sim_chaos_cell_alloc();
    require(handle != 0 && (handle & 1u) != 0, "could not allocate managed chaos cell");
    keel_sim_chaos_t* managed = (keel_sim_chaos_t*)(uintptr_t)handle;
    keel_sim_chaos_init(managed, 42);
    require(keel_sim_chaos_replay_hash(managed) == expected_hash,
            "managed and unmanaged init_chaos produced different initial replay_hash");

    managed_chaos_stress_t ctx = {managed, 0};
#if defined(_WIN32)
    HANDLE worker = CreateThread(NULL, 0, managed_chaos_reader_thread, &ctx, 0, NULL);
    require(worker != NULL, "could not start managed chaos stress thread");
#else
    pthread_t worker;
    require(pthread_create(&worker, NULL, managed_chaos_reader_thread, &ctx) == 0,
            "could not start managed chaos stress thread");
#endif
    for (uint64_t i = 0; i < 4000; ++i) {
        keel_sim_chaos_init(managed, i);
    }
    __atomic_store_n(&ctx.done, 1u, __ATOMIC_RELEASE);
#if defined(_WIN32)
    require(WaitForSingleObject(worker, INFINITE) == WAIT_OBJECT_0,
            "could not join managed chaos stress thread");
    require(CloseHandle(worker), "could not close managed chaos stress thread handle");
#else
    require(pthread_join(worker, NULL) == 0, "could not join managed chaos stress thread");
#endif

    keel_sim_chaos_init(managed, 42);
    require(keel_sim_chaos_replay_hash(managed) == expected_hash,
            "managed chaos cell state corrupted after concurrent init_chaos");
    kova_sim_chaos_cell_release(handle);
}

static void test_sim_rng_transcript(void) {
    keel_sim_chaos_t chaos;
    keel_sim_chaos_init(&chaos, 42);
    const uint64_t handle = (uint64_t)(uintptr_t)&chaos;
    require(keel_sim_cap_clock_now_ns(handle) == UINT64_C(1000001000), "wrong simulated clock");
    require(keel_sim_cap_rng_next_u64(handle) == UINT64_C(0xbdd732262feb6e95),
            "wrong first simulated RNG value");
    require(keel_sim_cap_rng_next_u64(handle) == UINT64_C(0x28efe333b266f103),
            "wrong second simulated RNG value");
    require(keel_sim_chaos_replay_hash(&chaos) == UINT64_C(0x151c13b3369c733d),
            "simulated RNG changed the fixed-seed transcript");
    test_sim_managed_init_concurrency();
}

typedef char wire_v2_size_is_4740[sizeof(wire_v2_t) == 4740 ? 1 : -1];

static void replace_checksum(uint8_t* wire, size_t size) {
    // Independent CRC reference, using the reversed polynomial one input bit at a time.
    uint32_t crc = UINT32_MAX;
    for (size_t i = 0; i < size - 4; ++i) {
        for (unsigned bit = 0; bit < 8; ++bit) {
            const bool mix = ((crc ^ (wire[i] >> bit)) & 1u) != 0;
            crc >>= 1;
            if (mix) crc ^= 0xedb88320u;
        }
    }
    for (size_t i = 0; i < 4; ++i) wire[size - 4 + i] = (uint8_t)(~crc >> (8 * i));
}

static void test_wire(const keel_crash_packet_t* packet) {
    wire_v1_t wire = {0};
    require(keel_debug_packet_encode(packet, wire, sizeof(wire)), "encode failed");
    require(memcmp(wire, "KEEL\1\0\0\0", 8) == 0, "wrong wire magic or version");
    wire_v1_t reference;
    memcpy(reference, wire, sizeof(reference));
    replace_checksum(reference, sizeof(reference));
    require(memcmp(reference, wire, sizeof(reference)) == 0, "wire checksum differs from reference");

    keel_crash_packet_t decoded = {0};
    require(keel_debug_packet_decode(&decoded, wire, sizeof(wire)), "decode failed");
    require(memcmp(packet, &decoded, sizeof(*packet)) == 0, "packet round trip changed fields");
    union {
        keel_crash_packet_t packet;
        wire_v1_t wire;
    } in_place;
    memcpy(in_place.wire, wire, sizeof(wire));
    require(keel_debug_packet_decode(&in_place.packet, in_place.wire, sizeof(wire)) &&
            memcmp(&in_place.packet, &decoded, sizeof(decoded)) == 0,
            "in-place v1 decode changed fields");
    wire_v1_t encoded_again = {0};
    require(keel_debug_packet_encode(&decoded, encoded_again, sizeof(encoded_again)) &&
            memcmp(encoded_again, wire, sizeof(encoded_again)) == 0, "wire round trip changed bytes");
    require(!keel_debug_packet_encode(packet, wire, sizeof(wire) - 1), "short output accepted");
    require(!keel_debug_packet_decode(&decoded, wire, sizeof(wire) - 1), "short input accepted");

    wire_v1_t damaged;
    memcpy(damaged, wire, sizeof(damaged));
    damaged[112] ^= 1;
    require(!keel_debug_packet_decode(&decoded, damaged, sizeof(damaged)), "damaged checksum accepted");
    const size_t fields[] = {0, 4, 32, 36};
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); ++i) {
        memcpy(damaged, wire, sizeof(damaged));
        damaged[fields[i]] = 0xff;
        replace_checksum(damaged, sizeof(damaged));
        require(!keel_debug_packet_decode(&decoded, damaged, sizeof(damaged)),
                "invalid header accepted with a valid checksum");
    }
    require(memcmp(packet, &decoded, sizeof(*packet)) == 0, "failed decode changed output");
}

static void test_v2_format_non_nul_image_name(void) {
    keel_crash_packet_v2_t packet = {0};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    packet.frame_count = 1;
    memcpy(packet.kind, "RuntimeTrap", 12);
    memcpy(packet.message, "oob-name-check", 15);
    packet.image_count = 1;
    packet.images[0].image_id = 1;
    packet.images[0].flags = KEEL_DEBUG_IMAGE_MAIN;
    packet.images[0].base_addr = 0x1000;
    packet.images[0].size = 0x1000;
    memset(packet.images[0].name, 'A', KEEL_DEBUG_IMAGE_NAME_SIZE);
    memcpy(packet.images[0].build_id, "BUILD_ID_SENTINEL", 18);
    packet.frames[0] = (keel_crash_frame_v2_t){0x1040, 0x40, 1, 0};

    char out[2048] = {0};
    size_t len = keel_debug_format_packet_v2(&packet, out, sizeof(out));
    require(len > 0 && len < sizeof(out), "v2 format failed for full-width image name");
    const char* frame_line = strstr(out, "#0 pc=0x1040 ");
    require(frame_line != NULL, "missing formatted v2 frame line");
    require(strstr(frame_line, "BUILD_ID_SENTINEL") == NULL, "frame line leaked build_id past image.name[128]");
    char expected_name[KEEL_DEBUG_IMAGE_NAME_SIZE + 6];
    memset(expected_name, 'A', KEEL_DEBUG_IMAGE_NAME_SIZE);
    memcpy(expected_name + KEEL_DEBUG_IMAGE_NAME_SIZE, "+0x40", 6);
    require(strstr(frame_line, expected_name) != NULL, "frame line did not emit exact 128-byte image name");

    /* Trailing slash at byte 127 (no NUL) must not underflow limit or read build_id. */
    memset(packet.images[0].name, 'B', KEEL_DEBUG_IMAGE_NAME_SIZE - 1);
    packet.images[0].name[KEEL_DEBUG_IMAGE_NAME_SIZE - 1] = '/';
    memset(out, 0, sizeof(out));
    len = keel_debug_format_packet_v2(&packet, out, sizeof(out));
    require(len > 0 && len < sizeof(out), "v2 format failed for trailing-slash image name");
    frame_line = strstr(out, "#0 pc=0x1040 ");
    require(frame_line != NULL, "missing formatted v2 frame line for trailing slash");
    require(strstr(frame_line, "BUILD_ID_SENTINEL") == NULL, "trailing-slash frame leaked build_id");
    require(strstr(frame_line, " +0x40 ") != NULL, "trailing-slash frame did not emit empty basename");
}

#if !defined(_WIN32)
static volatile sig_atomic_t g_sig_v2_ok = 0;
static char g_sig_v2_buf[1024];

static void sigusr1_format_v2_handler(int signo) {
    (void)signo;
    keel_crash_packet_v2_t packet = {0};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    packet.frame_count = 1;
    packet.kind[0] = 'S';
    packet.kind[1] = 'i';
    packet.kind[2] = 'g';
    packet.message[0] = 'o';
    packet.message[1] = 'k';
    packet.image_count = 1;
    packet.images[0].image_id = 1;
    packet.images[0].base_addr = 0x2000;
    packet.images[0].size = 0x100;
    packet.images[0].name[0] = 'a';
    packet.frames[0] = (keel_crash_frame_v2_t){0x2010, 0x10, 1, 0};
    size_t n = keel_debug_format_packet_v2(&packet, g_sig_v2_buf, sizeof(g_sig_v2_buf));
    g_sig_v2_ok = (n > 0 && n < sizeof(g_sig_v2_buf)) ? 1 : -1;
}

static void test_v2_format_async_signal_safe(void) {
    g_sig_v2_ok = 0;
    memset(g_sig_v2_buf, 0, sizeof(g_sig_v2_buf));
    struct sigaction sa = {0}, old_sa = {0};
    sa.sa_handler = sigusr1_format_v2_handler;
    sigemptyset(&sa.sa_mask);
    require(sigaction(SIGUSR1, &sa, &old_sa) == 0, "sigaction install failed");
    require(raise(SIGUSR1) == 0, "raise(SIGUSR1) failed");
    require(sigaction(SIGUSR1, &old_sa, NULL) == 0, "sigaction restore failed");
    require(g_sig_v2_ok == 1, "keel_debug_format_packet_v2 failed inside signal handler");
    require(strstr(g_sig_v2_buf, "Sig: ok") != NULL && strstr(g_sig_v2_buf, "#0 pc=0x2010 a+0x10") != NULL,
            "signal-formatted v2 packet content mismatch");
}
#endif

static void test_v2_golden_wire(void) {
    keel_crash_packet_v2_t packet = {0};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    packet.domain_id = 0x0807060504030201;
    packet.frame_count = 1;
    packet.kind[0] = 'K';
    packet.image_count = 1;
    packet.images[0].image_id = 9;
    packet.images[0].flags = KEEL_DEBUG_IMAGE_MAIN;
    packet.images[0].base_addr = 0x0200;
    packet.images[0].size = 0x100;
    packet.images[0].name[0] = 'N';
    packet.images[0].build_id[0] = 'a';
    packet.frames[0] = (keel_crash_frame_v2_t){0x0223, 0x23, 9, 0};
    packet.module_base = 0x0200;

    wire_v2_t expected = {0};
    memcpy(expected, "KEEL\2\0\0\0", 8);
    for (uint8_t i = 1; i <= 8; ++i) expected[7 + i] = i;
    expected[36] = 1;
    expected[48] = 'K';
    expected[368] = 1;
    expected[376] = 9;
    expected[380] = 1;
    expected[385] = 2;
    expected[393] = 1;
    expected[408] = 'N';
    expected[536] = 'a';
    expected[3960] = 0x23;
    expected[3961] = 2;
    expected[3968] = 0x23;
    expected[3976] = 9;
    expected[4729] = 2;
    replace_checksum(expected, sizeof(expected));
    wire_v2_t wire = {0};
    require(keel_debug_packet_v2_encode(&packet, wire, sizeof(wire)) &&
            memcmp(wire, expected, sizeof(wire)) == 0,
            "v2 wire format changed");

    union {
        keel_crash_packet_v2_t packet;
        uint8_t wire[sizeof(wire) + 1];
    } overlapping;
    memcpy(overlapping.wire + 1, wire, sizeof(wire));
    require(keel_debug_packet_v2_decode(&overlapping.packet, overlapping.wire + 1, sizeof(wire)) &&
            memcmp(&overlapping.packet, &packet, sizeof(packet)) == 0,
            "overlapping v2 decode changed fields");

    const keel_fatal_trap_packet_v1_t trap = {packet, {5, 1, 3, 2, 17, 23}};
    union {
        keel_fatal_trap_packet_v1_t packet;
        uint8_t wire[KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE];
    } in_place;
    require(keel_debug_fatal_trap_packet_encode(&trap, in_place.wire, sizeof(in_place.wire)) &&
            keel_debug_fatal_trap_packet_decode(&in_place.packet, in_place.wire, sizeof(in_place.wire)) &&
            memcmp(&in_place.packet, &trap, sizeof(trap)) == 0,
            "in-place fatal trap decode changed fields");
}

#if !defined(_WIN32)
typedef void (*crash_fixture_fn)(const char* path);

static int run_crash_child(crash_fixture_fn body, uint8_t* wire, size_t size) {
    char path[] = "/tmp/keel-rt-debug-XXXXXX";
    int fd = mkstemp(path);
    require(fd >= 0 && close(fd) == 0, "could not create crash output");
    pid_t child = fork();
    require(child >= 0, "fork failed");
    if (child == 0) {
        struct rlimit limit = {0, 0};
        if (setrlimit(RLIMIT_CORE, &limit) != 0) _Exit(2);
        body(path);
        _Exit(3);
    }
    int status = 0;
    require(waitpid(child, &status, 0) == child, "waitpid failed");
    FILE* file = fopen(path, "rb");
    require(file != NULL, "crash did not create a packet");
    const size_t bytes = fread(wire, 1, size, file);
    const int trailing = fgetc(file);
    fclose(file);
    require(unlink(path) == 0, "could not remove crash packet");
    require(bytes == size && trailing == EOF, "crash packet has the wrong size");
    return status;
}

static void* signal_in_active_async_frame(void* arg) {
    (void)arg;
    keel_async_frame_hdr_t frame = {0};
    keel_async_frame_push(&frame, "fault", 32);
    const uintptr_t invalid = 0xdeadbeef;
    frame.parent = (keel_async_frame_hdr_t*)invalid;
    keel_exec_rec_t* carrier = keel_carrier_bound();
    require(carrier != NULL, "test needs a bound cleanup slot");
    *keel_carrier_cleanup_slot(carrier) = (keel_cleanup_node_t*)invalid;

    require(raise(SIGSEGV) == 0, "raise failed");
    return NULL;
}

static void check_worker_altstack(void) {
    stack_t stack = {0};
    require(sigaltstack(NULL, &stack) == 0 && !(stack.ss_flags & SS_DISABLE),
            "crash worker has no alternate stack");
    keel_exec_rec_t* carrier = keel_carrier_bound();
    keel_debug_prepare_thread_stack();
    stack_t repeat = {0};
    require(sigaltstack(NULL, &repeat) == 0 && repeat.ss_sp == stack.ss_sp &&
            repeat.ss_size == stack.ss_size && keel_carrier_bound() == carrier,
            "repeated stack preparation changed the worker stack or carrier");
}

static void signal_on_carrier(void* arg) {
    (void)arg;
    check_worker_altstack();
    keel_sl_sched_t* scheduler = keel_sl_sched_create_local(1);
    require(scheduler &&
            keel_sl_sched_spawn(scheduler, signal_in_active_async_frame, NULL) == KEEL_SPAWN_OK,
            "could not start stackless fault fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

static void run_signal_fixture(const char* path) {
    require(keel_debug_install_crash_handlers(path), "could not install carrier crash handlers");
    keel_ws_sched_t* workers = keel_ws_sched_create(1, 1);
    require(workers &&
            keel_ws_sched_spawn(workers, signal_on_carrier, NULL) == KEEL_SPAWN_OK,
            "could not start crash worker");
    keel_ws_sched_wait_idle(workers, keel_monotonic_now_ns() + UINT64_C(5000000000));
}

static void* signal_on_stackless_worker(void* arg) {
    (void)arg;
    check_worker_altstack();
    require(raise(SIGSEGV) == 0, "stackless worker raise failed");
    return NULL;
}

static void run_stackless_signal_fixture(const char* path) {
    require(keel_debug_install_crash_handlers(path), "could not install stackless crash handlers");
    keel_sl_sched_t* scheduler = keel_sl_sched_create(1, 1);
    require(scheduler && keel_sl_sched_spawn(scheduler, signal_on_stackless_worker, NULL) == KEEL_SPAWN_OK,
            "could not spawn threaded stackless fault fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

static void* trap_in_active_async_frame(void* arg) {
    (void)arg;
    keel_async_frame_hdr_t frame = {0};
    keel_async_frame_push(&frame, "trap", 32);
    keel_async_frame_set_point(&frame, 17);
    keel_cleanup_node_t defer = {0}, using_slot = {0};
    keel_cleanup_push(&defer, KEEL_CLEANUP_KIND_DEFER, NULL, NULL);
    keel_cleanup_push(&using_slot, KEEL_CLEANUP_KIND_USING, NULL, NULL);
    keel_current_frame()->shared_write_lock_depth = 1;
    keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "fatal quota trap");
    return NULL;
}

static void run_trap_fixture(const char* path) {
    require(setenv("KEEL_CRASH_OUT", path, 1) == 0, "could not set crash output environment");
    keel_rt_domain_boot();
    keel_sl_sched_t* scheduler = keel_sl_sched_create_local(1);
    require(scheduler &&
            keel_sl_sched_spawn(scheduler, trap_in_active_async_frame, NULL) == KEEL_SPAWN_OK,
            "could not start controlled trap fixture");
    keel_sl_sched_wait_idle(scheduler, 0);
}

static void* contend_for_crash_packet(void* arg) {
    const bool trap_contender = *(const bool*)arg;
    const struct timespec pause = {0, 1000000};
    while (__atomic_load_n(&split_crash_write, __ATOMIC_ACQUIRE) != SPLIT_FIRST_HALF_WRITTEN)
        nanosleep(&pause, NULL);
    __atomic_store_n(&split_crash_write, SPLIT_CONTENDER_READY, __ATOMIC_RELEASE);
    if (trap_contender) keel_rt_fatal_trap("competing fatal trap");
    raise(SIGBUS);
    return NULL;
}

static void run_competing_crashes(const char* path, bool trap_writer, bool trap_contender) {
    alarm(5);
    require(keel_debug_install_crash_handlers(path), "could not install competing crash handlers");
    pthread_t contender;
    require(pthread_create(&contender, NULL, contend_for_crash_packet, &trap_contender) == 0,
            "could not start competing crash thread");
    __atomic_store_n(&split_crash_write, SPLIT_ARMED, __ATOMIC_RELEASE);
    if (trap_writer) keel_rt_fatal_trap("first fatal trap");
    raise(SIGABRT);
    require(pthread_join(contender, NULL) == 0, "could not join competing crash thread");
}

static void run_signal_vs_signal(const char* path) {
    run_competing_crashes(path, false, false);
}

static void run_signal_vs_trap(const char* path) {
    run_competing_crashes(path, false, true);
}

static void run_trap_vs_signal(const char* path) {
    run_competing_crashes(path, true, false);
}

static void test_competing_crashes(void) {
    wire_v2_t signal = {0};
    keel_crash_packet_v2_t crash = {0};
    int status = run_crash_child(run_signal_vs_signal, signal, sizeof(signal));
    require(WIFSIGNALED(status) &&
            (WTERMSIG(status) == SIGABRT || WTERMSIG(status) == SIGBUS) &&
            keel_debug_packet_v2_decode(&crash, signal, sizeof(signal)) &&
            strcmp(crash.kind, "SIGABRT") == 0, "concurrent signal truncated the first packet");

    status = run_crash_child(run_signal_vs_trap, signal, sizeof(signal));
    require(((WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT) ||
             (WIFEXITED(status) && WEXITSTATUS(status) == 101)) &&
            keel_debug_packet_v2_decode(&crash, signal, sizeof(signal)) &&
            strcmp(crash.kind, "SIGABRT") == 0, "concurrent fatal trap truncated the signal packet");

    uint8_t trap[KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE] = {0};
    keel_fatal_trap_packet_v1_t fatal = {0};
    status = run_crash_child(run_trap_vs_signal, trap, sizeof(trap));
    require(((WIFSIGNALED(status) && WTERMSIG(status) == SIGBUS) ||
             (WIFEXITED(status) && WEXITSTATUS(status) == 101)) &&
            keel_debug_fatal_trap_packet_decode(&fatal, trap, sizeof(trap)) &&
            strcmp(fatal.crash.message, "first fatal trap") == 0,
            "concurrent signal truncated the fatal trap packet");
}

static void test_crash_handlers(void) {
    wire_v2_t signal = {0};
    const crash_fixture_fn fixtures[] = {run_signal_fixture, run_stackless_signal_fixture};
    for (size_t i = 0; i < sizeof(fixtures) / sizeof(fixtures[0]); ++i) {
        int status = run_crash_child(fixtures[i], signal, sizeof(signal));
        require(WIFSIGNALED(status) && WTERMSIG(status) == SIGSEGV, "original signal status was lost");
        keel_crash_packet_v2_t crash = {0};
        require(keel_debug_packet_v2_decode(&crash, signal, sizeof(signal)) &&
                strcmp(crash.kind, "SIGSEGV") == 0 && crash.frame_count == 1 &&
                crash.frames[0].pc && crash.image_count, "signal packet is invalid or incomplete");
    }

    uint8_t trap[KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE] = {0};
    int status = run_crash_child(run_trap_fixture, trap, sizeof(trap));
    require(WIFEXITED(status) && WEXITSTATUS(status) == 101, "controlled trap exit status was lost");
    uint8_t reference[sizeof(trap)];
    memcpy(reference, trap, sizeof(reference));
    replace_checksum(reference, sizeof(reference));
    keel_fatal_trap_packet_v1_t fatal = {0};
    require(memcmp(trap, "TRAP\1\0\0\0", 8) == 0 && memcmp(trap, reference, sizeof(trap)) == 0 &&
            keel_debug_fatal_trap_packet_decode(&fatal, trap, sizeof(trap)),
            "controlled trap packet is invalid");
    require(fatal.summary.trap_kind == KEEL_TRAP_KIND_QUOTA_EXCEEDED &&
            fatal.summary.cleanup_depth == 2 && fatal.summary.cleanup_top_kind == KEEL_CLEANUP_KIND_USING &&
            fatal.summary.holding_shared_lock == 1 && fatal.summary.async_site_id == 17 &&
            fatal.summary.flight_seq == 0 && fatal.crash.image_count && fatal.crash.frame_count &&
            strcmp(fatal.crash.message, "fatal quota trap") == 0,
            "controlled trap did not retain its pre-unwind state");
}
#endif

extern void kova_debug_expand_packet(keel_crash_packet_v2_t* out, const keel_crash_packet_t* base);

static void test_expand_packet_bounds(void) {
    keel_crash_packet_t v1 = {0};
    v1.magic = KEEL_CRASH_PACKET_MAGIC;
    v1.version = KEEL_CRASH_PACKET_VERSION;
    v1.domain_id = 7;
    v1.task_id = 11;
    v1.thread_id = 13;
    v1.carrier_kind = KEEL_CRASH_CARRIER_OS;
    v1.frame_count = 64;
    v1.timestamp_ns = UINT64_C(123456789);
    memcpy(v1.kind, "BoundsTest", 11);
    memcpy(v1.message, "oversized frame_count", 22);
    for (size_t i = 0; i < KEEL_CRASH_MAX_FRAMES; ++i) {
        v1.frames[i] = UINT64_C(0x100000) + (uint64_t)(i * 16);
    }
    v1.module_base = UINT64_C(0x123456789abcdef0);

    struct {
        keel_crash_packet_v2_t pkt;
        uint8_t canary[64];
    } guarded;
    memset(&guarded, 0, sizeof(guarded));
    memset(guarded.canary, 0xa5, sizeof(guarded.canary));

    kova_debug_expand_packet(NULL, &v1);
    kova_debug_expand_packet(&guarded.pkt, NULL);

    kova_debug_expand_packet(&guarded.pkt, &v1);
    require(guarded.pkt.frame_count == KEEL_CRASH_MAX_FRAMES,
            "expand_packet did not clamp frame_count to KEEL_CRASH_MAX_FRAMES");
    require(guarded.pkt.module_base == v1.module_base,
            "expand_packet overwrote module_base past the 32nd frame");
    require(guarded.pkt.frames[0].pc == v1.frames[0] &&
                guarded.pkt.frames[KEEL_CRASH_MAX_FRAMES - 1].pc ==
                    v1.frames[KEEL_CRASH_MAX_FRAMES - 1],
            "expand_packet did not preserve the first 32 frames");
    for (size_t i = 0; i < sizeof(guarded.canary); ++i) {
        require(guarded.canary[i] == 0xa5,
                "expand_packet wrote past sizeof(keel_crash_packet_v2_t)");
    }

    wire_v2_t wire = {0};
    require(keel_debug_packet_v2_encode(&guarded.pkt, wire, sizeof(wire)),
            "clamped v2 packet failed wire encoding validation");

    keel_crash_packet_v2_t* exact = (keel_crash_packet_v2_t*)malloc(sizeof(*exact));
    require(exact != NULL, "could not allocate exact v2 packet");
    kova_debug_expand_packet(exact, &v1);
    require(exact->frame_count == KEEL_CRASH_MAX_FRAMES &&
                exact->module_base == v1.module_base &&
                keel_debug_packet_v2_encode(exact, wire, sizeof(wire)),
            "heap-allocated exact v2 packet failed expand_packet bounds check");
    free(exact);
}

static void test_images_and_v2(void) {
    const uint64_t kAlphaBase = UINT64_C(0x700000000000);
    const uint64_t kBetaBase = UINT64_C(0x700010000000);
    require(keel_debug_register_image("libalpha.dylib", kAlphaBase, UINT64_C(0x10000),
                                      "ALPHA-BUILD-ID"),
            "could not register the first image");
    require(keel_debug_register_image("libbeta.dylib", kBetaBase, UINT64_C(0x8000), "BETA-BUILD-ID"),
            "could not register the second image");
    require(keel_debug_register_image("libalpha.dylib", kAlphaBase, UINT64_C(0x10000),
                                      "ALPHA-BUILD-ID"),
            "re-registering an identical image failed");

    keel_debug_image_record_t images[KEEL_CRASH_MAX_IMAGES] = {{0}};
    const size_t count = keel_debug_snapshot_images(images, KEEL_CRASH_MAX_IMAGES);
    require(count >= 2 && count <= KEEL_CRASH_MAX_IMAGES, "image snapshot count is wrong");
    uint32_t alpha_id = 0;
    uint32_t beta_id = 0;
    uint32_t main_id = 0;
    bool found_main = false;
    for (size_t index = 0; index < count; ++index) {
        if (strcmp(images[index].name, "libalpha.dylib") == 0) {
            alpha_id = images[index].image_id;
            require(images[index].base_addr == kAlphaBase &&
                        strcmp(images[index].build_id, "ALPHA-BUILD-ID") == 0,
                    "first image snapshot lost its identity");
        } else if (strcmp(images[index].name, "libbeta.dylib") == 0) {
            beta_id = images[index].image_id;
        } else if (images[index].flags & KEEL_DEBUG_IMAGE_MAIN) {
            main_id = images[index].image_id;
            found_main = true;
        }
    }
    require(alpha_id && beta_id && alpha_id != beta_id, "registered image ids are missing");
    require(found_main && main_id, "loader discovery did not register the main executable");

    keel_crash_packet_v2_t packet = {0};
    rt_debug_capture_site_v2(&packet);
    require(packet.magic == KEEL_CRASH_PACKET_MAGIC &&
                packet.version == KEEL_CRASH_PACKET_V2_VERSION,
            "wrong v2 packet header");
    require(packet.image_count >= 3 && packet.image_count <= KEEL_CRASH_MAX_IMAGES,
            "v2 packet lost registered images");
    require(packet.frame_count > 0, "v2 packet captured no frames");
    require(packet.frames[0].image_id == main_id && packet.frames[0].rel_addr > 0 &&
                packet.frames[0].pc == packet.module_base + packet.frames[0].rel_addr,
            "v2 frame was not resolved against the main image");

    char report[32768];
    const size_t report_size = keel_debug_format_packet_v2(&packet, report, sizeof(report));
    require(report_size > 0 && strstr(report, "VirtualTrap: v2 crash") &&
                strstr(report, "libalpha.dylib") && strstr(report, "libbeta.dylib") &&
                strstr(report, "+0x"),
            "v2 formatted report is incomplete");
    require(keel_debug_format_packet_v2(&packet, NULL, 0) == report_size,
            "v2 truncated formatting returned the wrong length");

    // Resolve a synthetic PC in a registered image independently of the loader.
    packet.frames[0].pc = kAlphaBase + UINT64_C(0x1234);
    packet.frames[0].rel_addr = UINT64_C(0x1234);
    packet.frames[0].image_id = alpha_id;
    require(keel_debug_format_packet_v2(&packet, report, sizeof(report)) > 0 &&
                strstr(report, "libalpha.dylib+0x1234"),
            "v2 did not format a module-relative frame");

    wire_v2_t wire = {0};
    require(keel_debug_packet_v2_encode(&packet, wire, sizeof(wire)), "v2 encode failed");
    require(memcmp(wire, "KEEL\2\0\0\0", 8) == 0, "wrong v2 wire magic or version");
    keel_crash_packet_v2_t decoded = {0};
    require(keel_debug_packet_v2_decode(&decoded, wire, sizeof(wire)), "v2 decode failed");
    require(memcmp(&packet, &decoded, sizeof(packet)) == 0, "v2 packet round trip changed fields");
    wire_v2_t again = {0};
    require(keel_debug_packet_v2_encode(&decoded, again, sizeof(again)) &&
            memcmp(again, wire, sizeof(again)) == 0,
            "v2 wire round trip changed bytes");
    require(!keel_debug_packet_v2_decode(&decoded, wire, sizeof(wire) - 1),
            "short v2 input accepted");
    wire_v2_t damaged;
    memcpy(damaged, wire, sizeof(damaged));
    damaged[96] ^= 1;
    require(!keel_debug_packet_v2_decode(&decoded, damaged, sizeof(damaged)),
            "damaged v2 checksum accepted");
}

extern int32_t kova_pal_debug_offline(const char* path, uint64_t base, uint64_t address,
                                      char* out, size_t size);

static void test_offline_symbolizer_bounds(const keel_crash_packet_t* packet,
                                           const char* self_path,
                                           const char* debug_object) {
    const char* target = (debug_object && *debug_object) ? debug_object : self_path;
    const uint64_t base = packet->module_base;
    const uint64_t address = packet->frames[0] > base ? packet->frames[0] - 1 : packet->frames[0];
    char out[64];
    memset(out, 0x5a, sizeof(out));

    require(kova_pal_debug_offline("/no-such-image/test_rt_debug", base, address, NULL, sizeof(out)) == -1,
            "offline symbolizer accepted NULL output buffer");
    require(kova_pal_debug_offline("/no-such-image/test_rt_debug", base, address, NULL, 0) == -1,
            "offline symbolizer accepted NULL output buffer with zero capacity");
    require(kova_pal_debug_offline("/no-such-image/test_rt_debug", base, address, out, 0) == -1 &&
                out[0] == 0x5a,
            "offline symbolizer accepted zero output capacity or modified buffer");
    require(kova_pal_debug_offline(NULL, base, address, out, sizeof(out)) == -1,
            "offline symbolizer accepted NULL object path");
    require(kova_pal_debug_offline("", base, address, out, sizeof(out)) == -1,
            "offline symbolizer accepted empty object path");
    if (target && *target) {
        require(kova_pal_debug_offline(target, base, address, NULL, sizeof(out)) == -1,
                "offline symbolizer accepted NULL output buffer for valid object");
        require(kova_pal_debug_offline(target, base, address, out, 0) == -1 && out[0] == 0x5a,
                "offline symbolizer accepted zero output capacity for valid object");
    }

#if defined(_WIN32)
    if (target && *target) {
        char one[2] = {0x5a, 0x5a};
        require(kova_pal_debug_offline(target, base, address, one, 1) == -1 && one[1] == 0x5a,
                "Windows offline symbolizer did not return unavailable for minimum capacity");
        require(kova_pal_debug_offline(target, base, address, out, sizeof(out)) == -1,
                "Windows offline symbolizer did not return unavailable");
    }
#else
    if (target && *target) {
        char full[512];
        memset(full, 0x5a, sizeof(full));
        const int32_t full_len = kova_pal_debug_offline(target, base, address, full, sizeof(full));
        char one[2] = {0x5a, 0x5a};
        const int32_t one_len = kova_pal_debug_offline(target, base, address, one, 1);
        if (full_len >= 0) {
            require((size_t)full_len < sizeof(full) && full[full_len] == '\0' &&
                        strlen(full) == (size_t)full_len,
                    "offline symbolizer returned an improperly terminated normal output");
            require(one_len == 0 && one[0] == '\0' && one[1] == 0x5a,
                    "offline symbolizer minimum capacity did not write only NUL");
            if (full_len > 1) {
                char truncated[9];
                const size_t cap = (size_t)full_len < sizeof(truncated) - 1
                                       ? (size_t)full_len
                                       : sizeof(truncated) - 1;
                memset(truncated, 0x5a, sizeof(truncated));
                const int32_t trunc_len =
                    kova_pal_debug_offline(target, base, address, truncated, cap);
                require(trunc_len == (int32_t)(cap - 1) && truncated[cap - 1] == '\0' &&
                            truncated[cap] == 0x5a && memcmp(truncated, full, cap - 1) == 0,
                        "offline symbolizer truncated output did not match prefix or overflowed");
            }
        } else {
            require(one_len == -1 && one[1] == 0x5a,
                    "offline symbolizer failed inconsistently with minimum capacity");
        }
    }
#endif
}

static void test_symbols(keel_crash_packet_t packet, const char* debug_object, const char* stripped_object) {
    char frame[1024];
#if !defined(_WIN32)
    require(keel_debug_symbolize_frame(&packet, 0, NULL, frame, sizeof(frame)) > 0 &&
            strstr(frame, "<unknown>") == NULL, "live frame lacks a symbol or module");
#endif
    char report[32768];
    require(keel_debug_format_packet(&packet, NULL, report, sizeof(report)) > 0 &&
            strstr(report, "VirtualTrap: worker crash") && strstr(report, "carrier=vthread") &&
            strstr(report, "#0 0x"), "formatted report is incomplete");
    char tiny[2];
    require(keel_debug_format_packet(&packet, NULL, tiny, sizeof(tiny)) ==
            keel_debug_format_packet(&packet, NULL, NULL, 0) && tiny[1] == '\0',
            "truncated formatting returned the wrong length");

    // Keep the PC relative to the original image, but force a different load
    // address so a process-local lookup cannot satisfy the offline assertions.
    const uint64_t offset = packet.frames[0] - packet.module_base;
    require(offset < UINT64_C(0x10000000), "first captured frame is outside the test executable");
    packet.module_base += UINT64_C(0x100000000);
    packet.frames[0] = packet.module_base + offset;
    const keel_debug_image_t missing = {"/no-such-image/test_rt_debug", offset + 1};
    require(keel_debug_symbolize_frame(&packet, 0, &missing, frame, sizeof(frame)) > 0 &&
            strncmp(frame, "test_rt_debug+0x", 16) == 0, "offline module fallback failed");
    const keel_debug_image_t outside = {missing.path, 1};
    require(keel_debug_symbolize_frame(&packet, 0, &outside, frame, sizeof(frame)) > 0 &&
            strncmp(frame, "<unknown>+0x", 12) == 0, "frame outside the image was misattributed");

    if (debug_object && *debug_object) {
        const keel_debug_image_t image = {debug_object, offset + 1};
        require(keel_debug_symbolize_frame(&packet, 0, &image, frame, sizeof(frame)) > 0 &&
                strstr(frame, "rt_debug_capture_site") && strstr(frame, "test_rt_debug.c:"),
                "offline symbolizer did not resolve the captured DWARF call site");
        printf("Offline DWARF: %s\n", frame);
    }
    if (stripped_object && *stripped_object) {
        const keel_debug_image_t image = {stripped_object, offset + 1};
        // A symbolizer may find an external debug object that matches a
        // stripped executable. The missing-image case above tests fallback.
        require(keel_debug_symbolize_frame(&packet, 0, &image, frame, sizeof(frame)) > 0 &&
                strstr(frame, "+0x"),
                "stripped executable did not produce a usable module or symbol");
        printf("Stripped image: %s\n", frame);
    }
}

/* Use an unmanaged OS thread so no runtime thread wrapper prepares it first. */
#if defined(_WIN32)
static DWORD WINAPI capture_cold_thread(void* arg) {
    rt_debug_capture_site(arg, NULL, NULL);
    return 0;
}
#else
static void* capture_cold_thread(void* arg) {
    rt_debug_capture_site(arg, NULL, NULL);
    return NULL;
}
#endif

int main(int argc, char** argv) {
#if defined(__APPLE__) || defined(__linux__)
    test_elf_note_mapping();
    test_elf_phdr_load_bias();
    test_elf_note_alignment();
#endif
#if defined(__APPLE__) || defined(__GLIBC__)
    verify_allocation_watch();
#endif

    // Exercise a fresh OS thread before any runtime or debug key is initialized.
    keel_crash_packet_t first = {0};
#if defined(_WIN32)
    HANDLE cold = CreateThread(NULL, 0, capture_cold_thread, &first, 0, NULL);
    require(cold != NULL, "could not start cold native thread");
    require(WaitForSingleObject(cold, INFINITE) == WAIT_OBJECT_0,
            "could not join cold native thread");
    require(CloseHandle(cold), "could not close cold native thread handle");
#else
    pthread_t cold;
    require(pthread_create(&cold, NULL, capture_cold_thread, &first) == 0,
            "could not start cold native thread");
    require(pthread_join(cold, NULL) == 0, "could not join cold native thread");
#endif
    check_packet(&first, KEEL_CRASH_CARRIER_OS);
    require(!first.task_id && !first.domain_id && !first.kind[0] && !first.message[0],
            "cold native capture has unexpected runtime context");

    require(keel_debug_prepare_thread(), "could not prepare native thread");
    test_trap_info();
    test_legacy_trap_out_parameter();
    test_evidence_frames();
    keel_domain_t domain = {0};
    keel_domain_boot(&domain, 42, 1 << 20, 1);
    keel_context_frame_t* frame = keel_current_frame();
    keel_domain_t* prior_domain = frame->domain;
    frame->domain = &domain;

    char oversized[300];
    memset(oversized, 'x', sizeof(oversized) - 1);
    oversized[sizeof(oversized) - 1] = '\0';
    keel_fatal_crash_packet_t native = {0};
    rt_debug_capture_site(&native, oversized, oversized);
    check_packet(&native, KEEL_CRASH_CARRIER_OS);
    require(native.thread_id != first.thread_id && native.domain_id == 42 && !native.task_id,
            "wrong prepared native identity");
    require(strlen(native.kind) == sizeof(native.kind) - 1 &&
            strlen(native.message) == sizeof(native.message) - 1, "capture did not bound text");

    keel_crash_packet_t virtual_packet = {0};
    keel_ws_sched_t* mgr = keel_ws_sched_create(2, 4);
    require(mgr, "could not create WorkStealingTaskMgr");
    require(keel_ws_sched_spawn(mgr, capture_virtual, &virtual_packet) == KEEL_SPAWN_OK,
            "could not spawn a virtual thread");
    require(keel_ws_sched_wait_idle(mgr, keel_monotonic_now_ns() + UINT64_C(5000000000)),
            "virtual thread did not complete");
    keel_ws_sched_destroy(mgr);
    frame->domain = prior_domain;
    keel_domain_shutdown(&domain);

    check_packet(&virtual_packet, KEEL_CRASH_CARRIER_VTHREAD);
    require(virtual_packet.domain_id == 42 && virtual_packet.thread_id != native.thread_id &&
            virtual_packet.task_id != 0, "wrong virtual-thread identity");
    test_wire(&native);
    test_wire(&virtual_packet);
    test_images_and_v2();
    test_expand_packet_bounds();
    test_v2_golden_wire();
    test_v2_format_non_nul_image_name();
#if !defined(_WIN32)
    test_v2_format_async_signal_safe();
#endif
    test_sim_rng_transcript();
#if !defined(_WIN32)
    test_crash_handlers();
    test_competing_crashes();
#endif
    test_offline_symbolizer_bounds(&virtual_packet, argc > 0 ? argv[0] : NULL, argc > 1 ? argv[1] : NULL);
    test_symbols(virtual_packet, argc > 1 ? argv[1] : NULL, argc > 2 ? argv[2] : NULL);
    puts("rt_debug PASS");
    return 0;
}
