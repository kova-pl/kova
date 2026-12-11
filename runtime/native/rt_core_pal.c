/* Native backing storage and OS calls used by runtime/core. Kova forbids
 * module-level mutable globals, including the process-wide crash packet. */
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_debug.h"
#include "keel/runtime/rt_sim.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(_WIN32)
#include "rt_windows_utf8.h"
#endif

#if defined(__linux__)
#include "keel/runtime/rt_obs_stub.h"
#pragma weak keel_obs_record_process_fatal
#endif

static atomic_flag kova_domain_gate = ATOMIC_FLAG_INIT;

void kova_core_lock_domain(void) {
    while (atomic_flag_test_and_set_explicit(&kova_domain_gate, memory_order_acquire)) {}
}

void kova_core_unlock_domain(void) {
    atomic_flag_clear_explicit(&kova_domain_gate, memory_order_release);
}

bool kova_core_slot_cleanup_matches(const keel_cleanup_node_t* node, keel_cleanup_fn_t callback) {
    return node->fn == callback;
}

static void kova_core_free_cap_slot(keel_scoped_slot_t* slot) { free(slot); }

void kova_core_mark_heap_cap_slot(keel_scoped_slot_t* slot) {
    slot->dispose = kova_core_free_cap_slot;
}

bool kova_core_is_heap_cap_slot(const keel_scoped_slot_t* slot) {
    return slot->dispose == kova_core_free_cap_slot;
}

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
    if (evidence) {
        fputs(text, evidence);
        fclose(evidence);
    }
}
