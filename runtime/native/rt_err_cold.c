#if !defined(KEEL_WASM_MINIMAL)
#include "keel/runtime/rt_perf_counters.h"
#include "keel/runtime/rt_test.h"
#endif
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include <stdlib.h>
#include <string.h>
#endif
#include "rt_alloc_alignment.h"
#include "rt_causal_internal.h"

#if !defined(__wasm__) && !defined(KEEL_WASM_MINIMAL) && !defined(KOVA_RT_PURE_CAUSAL)
#if defined(__linux__)
#include "flight_recorder.h"
#endif

static KEEL_THREAD_LOCAL keel_task_causal_slot_t thread_causal;
static _Atomic uint64_t next_failure_id = 1;

static keel_task_causal_slot_t* current_causal_slot(void) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    return slot ? slot : &thread_causal;
}

struct keel_task_admission {
    keel_task_admission_t* next;
    int64_t breaker_id;
    uint64_t watermark;
};

static keel_task_admission_t** admission_link(keel_task_causal_slot_t* slot, int64_t breaker_id) {
    keel_task_admission_t** link = &slot->admissions;
    while (*link && (*link)->breaker_id != breaker_id) link = &(*link)->next;
    return link;
}

uint64_t keel_task_causal_admit(int64_t breaker_id) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    uint64_t watermark = (slot ? slot : &thread_causal)->failure.occurrence_id;
    /* A task with no failure has no earlier occurrence to exclude. */
    if (!watermark) return 0;
    if (!slot) slot = keel_carrier_thread_causal_slot(true);

    keel_task_admission_t* admission = malloc(sizeof(*admission));
    if (!admission) keel_rt_fatal_trap("cannot allocate breaker admission");
    *admission = (keel_task_admission_t){
        .next = slot->admissions,
        .breaker_id = breaker_id,
        .watermark = watermark,
    };
    slot->admissions = admission;
    return watermark;
}

uint64_t keel_task_causal_take_admission(int64_t breaker_id) {
    keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    if (!slot) slot = keel_carrier_thread_causal_slot(false);
    if (!slot) return 0;

    keel_task_admission_t** link = admission_link(slot, breaker_id);
    keel_task_admission_t* admission = *link;
    if (!admission) return 0;
    uint64_t watermark = admission->watermark;
    *link = admission->next;
    free(admission);
    return watermark;
}

uint64_t keel_task_causal_test_admission_count(void) {
    const keel_task_causal_slot_t* slot = keel_carrier_causal_slot();
    if (!slot) slot = keel_carrier_thread_causal_slot(false);
    if (!slot) return 0;

    uint64_t count = 0;
    for (const keel_task_admission_t* admission = slot->admissions; admission; admission = admission->next)
        ++count;
    return count;
}

void keel_task_causal_clear_admissions(keel_task_causal_slot_t* slot) {
    while (slot->admissions) {
        keel_task_admission_t* admission = slot->admissions;
        slot->admissions = admission->next;
        free(admission);
    }
}

const keel_failure_cause_t* keel_task_causal_current(void) {
    return &current_causal_slot()->failure;
}

uint64_t keel_task_causal_related_occurrence(void) {
    return current_causal_slot()->related_occurrence_id;
}

/* Explicit boundaries start the next chain without discarding past breadcrumbs. */
void keel_task_causal_prepare(uint64_t root_occurrence_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->retry_root = root_occurrence_id;
    slot->start_next = true;
}

uint64_t keel_task_causal_retry_enter(void) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->start_next = true;
    return slot->retry_root;
}

void keel_task_causal_retry_leave(uint64_t enclosing_root, bool succeeded) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    slot->retry_root = enclosing_root;
    slot->start_next = succeeded;
    slot->explicit_origin_pending = false;
}

static void causal_start(keel_task_causal_slot_t* slot, uint32_t site_id,
                         uint64_t cause_tag, uint64_t related_occurrence_id) {
    uint64_t id = atomic_fetch_add_explicit(&next_failure_id, 1, memory_order_relaxed);
    uint64_t root = slot->retry_root ? slot->retry_root : related_occurrence_id;
    slot->failure = (keel_failure_cause_t){
        .occurrence_id = id,
        .root_occurrence_id = root ? root : id,
        .cause_tag = cause_tag,
        .site_id = site_id,
    };
    slot->related_occurrence_id = related_occurrence_id;
    slot->start_next = false;
}

const keel_task_causal_slot_t* keel_task_causal_note_site(uint32_t site_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    if (slot->start_next || !slot->failure.occurrence_id)
        causal_start(slot, site_id, 0, 0);
    slot->explicit_origin_pending = false;
    uint32_t index = slot->cursor++ & 3u;
    slot->sites[index] = site_id;
    slot->breadcrumb_occurrences[index] = slot->failure.occurrence_id;
    if (slot->count < 4u) ++slot->count;
    return slot;
}

uint64_t keel_task_causal_fail(uint32_t site_id, uint64_t cause_tag, uint64_t related_occurrence_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    causal_start(slot, site_id, cause_tag, related_occurrence_id);
    keel_obs_record_err_propagation(site_id);
    slot->explicit_origin_pending = true;
    return slot->failure.occurrence_id;
}

uint64_t keel_task_causal_ensure_failure(uint32_t site_id, uint64_t cause_tag) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    if (slot->start_next || !slot->failure.occurrence_id)
        keel_task_causal_fail(site_id, cause_tag, 0);
    return slot->failure.root_occurrence_id;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_obs_record_err_propagation(uint32_t site_id) {
#if defined(__linux__)
    keel_obs_record_err_site(site_id);
#else
    keel_task_causal_note_site(site_id);
#endif
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#endif
void keel_obs_record_err_origin(uint32_t site_id) {
    keel_task_causal_slot_t* slot = current_causal_slot();
    /* An explicit cause can label the Err returned for that failure once. */
    if (!slot->explicit_origin_pending || slot->start_next)
        causal_start(slot, site_id, 0, 0);
    keel_obs_record_err_propagation(site_id);
}

uint32_t keel_obs_err_breadcrumb_at(uint32_t age) {
    const keel_task_causal_slot_t* slot = current_causal_slot();
    return age < slot->count ? slot->sites[(slot->cursor - 1u - age) & 3u] : 0;
}

uint64_t keel_task_causal_breadcrumb_occurrence_at(uint32_t age) {
    const keel_task_causal_slot_t* slot = current_causal_slot();
    return age < slot->count ? slot->breadcrumb_occurrences[(slot->cursor - 1u - age) & 3u] : 0;
}
#elif defined(__wasm__)
/* Wasm has no native task causal plane. These are only linked by resilience. */
KEEL_WASM_ABI uint64_t keel_task_causal_admit(int64_t breaker_id) { (void)breaker_id; return 0; }
KEEL_WASM_ABI uint64_t keel_task_causal_take_admission(int64_t breaker_id) { (void)breaker_id; return 0; }
KEEL_WASM_ABI const keel_failure_cause_t* keel_task_causal_current(void) { return NULL; }
KEEL_WASM_ABI uint64_t keel_task_causal_related_occurrence(void) { return 0; }
KEEL_WASM_ABI uint64_t keel_task_causal_retry_enter(void) { return 0; }
KEEL_WASM_ABI void keel_task_causal_retry_leave(uint64_t enclosing_root, bool succeeded) {
    (void)enclosing_root;
    (void)succeeded;
}
KEEL_WASM_ABI void keel_task_causal_prepare(uint64_t root_occurrence_id) {
    (void)root_occurrence_id;
}
KEEL_WASM_ABI uint64_t keel_task_causal_fail(uint32_t site_id, uint64_t cause_tag,
                                           uint64_t related_occurrence_id) {
    (void)site_id;
    (void)cause_tag;
    return related_occurrence_id;
}
KEEL_WASM_ABI uint64_t keel_task_causal_ensure_failure(uint32_t site_id, uint64_t cause_tag) {
    (void)site_id;
    (void)cause_tag;
    return 0;
}
#endif

/* Short error packets and their small extensions share a process-wide slab.
 * Larger records use dedicated blocks. The packet alone owns the block list. */
enum { COLD_CELL_SIZE = 256, COLD_SLAB_CELLS = 64 };

typedef struct cold_err_slab cold_err_slab_t;
typedef struct cold_err_block {
    struct cold_err_block* next;
    cold_err_slab_t* slab;
    _Alignas(KEEL_MALLOC_ALIGNMENT) unsigned char data[];
} cold_err_block_t;

struct cold_err_slab {
    cold_err_slab_t* next;
    cold_err_slab_t** link;
    cold_err_block_t* available;
    size_t used;
    _Alignas(KEEL_MALLOC_ALIGNMENT) unsigned char cells[COLD_SLAB_CELLS][COLD_CELL_SIZE];
};

_Static_assert(COLD_CELL_SIZE % KEEL_MALLOC_ALIGNMENT == 0, "cold slabs must align every cell");

#if defined(__wasm__)
static keel_wasm_lock_t cold_err_gate;
#define cold_err_lock keel_wasm_lock
#define cold_err_unlock keel_wasm_unlock
#else
static keel_wait_gate_t cold_err_gate;
#define cold_err_lock keel_wait_gate_lock
#define cold_err_unlock keel_wait_gate_unlock
#endif
static cold_err_slab_t* cold_err_available;
static KEEL_RT_ATOMIC(int64_t) cold_err_live;

static void cold_err_link_slab(cold_err_slab_t* slab) {
    slab->next = cold_err_available;
    slab->link = &cold_err_available;
    if (slab->next) slab->next->link = &slab->next;
    cold_err_available = slab;
}

static void cold_err_unlink_slab(cold_err_slab_t* slab) {
    *slab->link = slab->next;
    if (slab->next) slab->next->link = slab->link;
}

static cold_err_block_t* cold_err_alloc_block(size_t size) {
    if (size > COLD_CELL_SIZE - sizeof(cold_err_block_t)) {
        if (size > SIZE_MAX - sizeof(cold_err_block_t)) return NULL;
        cold_err_block_t* block = malloc(sizeof(*block) + size);
        if (block) block->slab = NULL;
        return block;
    }

    cold_err_lock(&cold_err_gate);
    cold_err_slab_t* slab = cold_err_available;
    if (!slab) {
        slab = malloc(sizeof(*slab));
        if (!slab) {
            cold_err_unlock(&cold_err_gate);
            return NULL;
        }
        slab->used = 0;
        slab->available = NULL;
        for (size_t i = 0; i < COLD_SLAB_CELLS; ++i) {
            cold_err_block_t* block = (void*)slab->cells[i];
            block->slab = slab;
            block->next = slab->available;
            slab->available = block;
        }
        cold_err_link_slab(slab);
    }
    cold_err_block_t* block = slab->available;
    slab->available = block->next;
    if (++slab->used == COLD_SLAB_CELLS) cold_err_unlink_slab(slab);
    cold_err_unlock(&cold_err_gate);
    return block;
}

static void cold_err_free_block(cold_err_block_t* block) {
    cold_err_slab_t* slab = block->slab;
    if (!slab) {
        free(block);
        return;
    }

    cold_err_lock(&cold_err_gate);
    if (slab->used-- == COLD_SLAB_CELLS) cold_err_link_slab(slab);
    block->next = slab->available;
    slab->available = block;
    if (!slab->used && (cold_err_available != slab || slab->next)) {
        cold_err_unlink_slab(slab);
        free(slab);
    }
    cold_err_unlock(&cold_err_gate);
}

typedef struct cold_err_field {
    const struct cold_err_field* next;
    const char* key;
    const char* value;
    bool opaque;
} cold_err_field_t;

typedef struct cold_err_frame {
    struct cold_err_frame* next;
    int64_t step; /* Depth change to the next frame in preorder. */
    const cold_err_field_t* fields;
    const char* code;
    const char* message;
    uint32_t site_id;
    bool next_task_cause;
} cold_err_frame_t;

typedef struct cold_err_packet cold_err_packet_t;
typedef struct {
    cold_err_packet_t* packet;
    int64_t depth;
    int64_t last_leaf_depth;
    const cold_err_frame_t* first_leaf;
    cold_err_frame_t* last_leaf;
    cold_err_frame_t frame;
    const char* formatted;
    const char* json;
    int64_t cause_count;
    keel_cold_err_t next_cause;
} cold_err_view_t;

struct cold_err_packet {
    cold_err_view_t root;
    cold_err_packet_t* owner; /* The aggregate now owning this packet's blocks. */
    cold_err_block_t* blocks;
    cold_err_block_t* tail;
    int64_t pins;
    bool aggregate_seen;
};

static cold_err_view_t* cold_err_view(keel_cold_err_t h) {
    return (cold_err_view_t*)(intptr_t)h;
}

static cold_err_packet_t* cold_err_owner(cold_err_packet_t* packet) {
    while (packet->owner) packet = packet->owner;
    return packet;
}

#if !defined(KEEL_WASM_MINIMAL)
static KEEL_RT_ATOMIC(uint64_t) cold_err_test_fail;
static KEEL_RT_ATOMIC(int64_t) cold_err_test_failures;

void keel_cold_err_test_fail_alloc(int64_t fail_after_allocs) {
    keel_rt_atomic_store(&cold_err_test_failures, 0, memory_order_relaxed);
    uint64_t state = fail_after_allocs < 0 ? 0 : (uint64_t)fail_after_allocs + 1;
    keel_rt_atomic_store(&cold_err_test_fail, state, memory_order_release);
}

int64_t keel_cold_err_test_alloc_failures(void) {
    return keel_rt_atomic_load(&cold_err_test_failures, memory_order_relaxed);
}

static bool cold_err_test_allow_alloc(void) {
    uint64_t state = keel_rt_atomic_load(&cold_err_test_fail, memory_order_relaxed);
    while (state > 0) {
        if (keel_rt_atomic_cas_weak(&cold_err_test_fail, &state, state - 1,
                                    memory_order_acq_rel, memory_order_relaxed)) {
            if (state > 1) return true;
            keel_rt_atomic_add(&cold_err_test_failures, 1, memory_order_relaxed);
            return false;
        }
    }
    return true;
}
#endif

uintptr_t kova_cold_try_record(cold_err_packet_t* packet, size_t size) {
    if (packet) packet = cold_err_owner(packet);
#if !defined(KEEL_WASM_MINIMAL)
    if (!cold_err_test_allow_alloc()) return 0;
#endif
    cold_err_block_t* block = cold_err_alloc_block(size);
    if (!block) return 0;
    cold_err_block_t* next = packet ? packet->blocks : NULL;
    if (!packet) {
        packet = (void*)block->data;
        packet->owner = NULL;
        packet->tail = block;
        packet->pins = 0;
        packet->aggregate_seen = false;
        keel_rt_atomic_add(&cold_err_live, 1, memory_order_relaxed);
#if !defined(KEEL_WASM_MINIMAL)
        keel_perf_count(KEEL_PERF_cold_err_allocs_total, 1);
#endif
    }
    block->next = next;
    packet->blocks = block;
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_record(block->data, KEEL_ALLOC_TRACK_COLD_ERR, size);
#endif
    return (uintptr_t)block->data;
}

static void* cold_err_alloc(cold_err_packet_t* packet, size_t size) {
    void* data = (void*)kova_cold_try_record(packet, size);
    if (!data) keel_trap("cold error allocation failed");
    return data;
}

void kova_cold_subtract_live(int64_t count) {
    keel_rt_atomic_sub(&cold_err_live, count, memory_order_relaxed);
}

keel_cold_err_t keel_cold_err_next_cause(keel_cold_err_t h) {
    return cold_err_view(h)->next_cause;
}

void keel_cold_err_link_cause(keel_cold_err_t previous, keel_cold_err_t next) {
    cold_err_view(previous)->next_cause = next;
}

uintptr_t kova_cold_allocate_record(void* packet, size_t size) {
    return (uintptr_t)cold_err_alloc(packet, size);
}

KEEL_WASM_ABI void keel_cold_err_free(keel_cold_err_t h) {
    if (!h) return;
    cold_err_packet_t* packet = cold_err_owner(cold_err_view(h)->packet);
    if (packet->pins > 0) return;
    cold_err_block_t* block = packet->blocks;
    while (block) {
        cold_err_block_t* next = block->next;
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_domain_release(block->data, KEEL_ALLOC_TRACK_COLD_ERR);
#endif
        cold_err_free_block(block);
        block = next;
    }
    kova_cold_subtract_live(1);
}

KEEL_WASM_ABI int64_t keel_cold_err_live_count(void) {
    return keel_rt_atomic_load(&cold_err_live, memory_order_relaxed);
}
