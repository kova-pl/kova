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

typedef struct cold_err_branch {
    struct cold_err_branch* next;
    cold_err_view_t view;
    cold_err_frame_t descendants[];
} cold_err_branch_t;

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

#if !defined(KOVA_RT_PURE_COLD_VIEW)
KEEL_WASM_ABI bool keel_cold_err_same_packet(keel_cold_err_t left, keel_cold_err_t right) {
    return left && right && cold_err_owner(cold_err_view(left)->packet) == cold_err_owner(cold_err_view(right)->packet);
}

KEEL_WASM_ABI bool keel_cold_err_packet_pinned(keel_cold_err_t h) {
    return h && cold_err_owner(cold_err_view(h)->packet)->pins > 0;
}

/* Pin the packet while a compiler enrichment guard owns the receiver. Every
 * successful pin is paired with an unpin; the final unpin-and-destroy
 * cleanup frees the packet exactly once. */
KEEL_WASM_ABI bool keel_cold_err_pin_packet(keel_cold_err_t h) {
    if (!h) return false;
    cold_err_packet_t* packet = cold_err_owner(cold_err_view(h)->packet);
    if (packet->pins == INT64_MAX) return false;
    ++packet->pins;
    return true;
}

KEEL_WASM_ABI void keel_cold_err_unpin_packet(keel_cold_err_t h) {
    if (!h) return;
    cold_err_packet_t* packet = cold_err_owner(cold_err_view(h)->packet);
    if (packet->pins == 0) keel_rt_fatal_trap("cold error packet unpin underflow");
    --packet->pins;
}
#endif

static void* cold_err_try_alloc(cold_err_packet_t* packet, size_t size) {
    if (packet) packet = cold_err_owner(packet);
#if !defined(KEEL_WASM_MINIMAL)
    if (!cold_err_test_allow_alloc()) return NULL;
#endif
    cold_err_block_t* block = cold_err_alloc_block(size);
    if (!block) return NULL;
    cold_err_block_t* next = packet ? packet->blocks : NULL;
    if (!packet) {
        packet = (void*)block->data;
        packet->owner = NULL;
        packet->tail = block;
        packet->pins = 0;
        packet->aggregate_seen = false;
    }
    block->next = next;
    packet->blocks = block;
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_record(block->data, KEEL_ALLOC_TRACK_COLD_ERR, size);
#endif
    return block->data;
}

static void* cold_err_alloc(cold_err_packet_t* packet, size_t size) {
    void* data = cold_err_try_alloc(packet, size);
    if (!data) keel_trap("cold error allocation failed");
    return data;
}

/* Include the two terminators in the same allocation as the owning record. */
static size_t cold_err_record_size(size_t prefix, const char* first, const char* second) {
    size_t first_size = strlen(first) + 1;
    size_t second_size = strlen(second) + 1;
    if (first_size > SIZE_MAX - prefix || second_size > SIZE_MAX - prefix - first_size) {
        keel_trap("cold error size overflow");
        return 0;
    }
    return prefix + first_size + second_size;
}

static void cold_err_copy_pair(char* dst, const char* first, const char* second,
                               const char** out_first, const char** out_second) {
    size_t count = strlen(first) + 1;
    *out_first = memcpy(dst, first, count);
    *out_second = memcpy(dst + count, second, strlen(second) + 1);
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_from_report(const char* code, const char* msg, const char* context, uint32_t site_id) {
    if (!code) code = "";
    if (!msg) msg = "";
    size_t size = cold_err_record_size(sizeof(cold_err_packet_t), code, msg);
    if (!size) return 0;
    size_t context_size = context && *context ? strlen(context) + 1 : 0;
    if (context_size && (size > SIZE_MAX - sizeof(cold_err_field_t) ||
                         context_size > SIZE_MAX - size - sizeof(cold_err_field_t))) {
        keel_trap("cold error size overflow");
        return 0;
    }
    size_t extra = context_size ? sizeof(cold_err_field_t) + context_size : 0;
    cold_err_packet_t* packet = cold_err_alloc(NULL, size + extra);
    if (!packet) return 0;
    packet->root = (cold_err_view_t){
        .packet = packet, .depth = 1,
        .first_leaf = &packet->root.frame, .last_leaf = &packet->root.frame,
        .frame = {.site_id = site_id},
    };
    char* text = (char*)(packet + 1);
    if (context_size) {
        cold_err_field_t* field = (void*)text;
        char* value = (char*)(field + 1);
        memcpy(value, context, context_size);
        *field = (cold_err_field_t){.value = value};
        packet->root.frame.fields = field;
        text = value + context_size;
    }
    cold_err_copy_pair(text, code, msg, &packet->root.frame.code, &packet->root.frame.message);
    keel_rt_atomic_add(&cold_err_live, 1, memory_order_relaxed);
#if !defined(KEEL_WASM_MINIMAL)
    keel_perf_count(KEEL_PERF_cold_err_allocs_total, 1);
#endif
    return (keel_cold_err_t)(uintptr_t)&packet->root;
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_new(const char* code, const char* msg, uint32_t site_id) {
    return keel_cold_err_from_report(code, msg, NULL, site_id);
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_context(keel_cold_err_t h, const char* code, const char* msg, uint32_t site_id) {
    if (!h) return keel_cold_err_new(code, msg, site_id);
    if (!code) code = "";
    if (!msg) msg = "";
    cold_err_view_t* prior = cold_err_view(h);
    size_t size = cold_err_record_size(sizeof(cold_err_view_t), code, msg);
    if (!size) return 0;
    if (prior->depth == INT64_MAX) {
        keel_trap("cold error depth overflow");
        return 0;
    }
    cold_err_view_t* view = cold_err_alloc(prior->packet, size);
    if (!view) return 0;
    *view = (cold_err_view_t){
        .packet = prior->packet, .depth = prior->depth + 1,
        .last_leaf_depth = prior->last_leaf_depth + 1,
        .first_leaf = prior->first_leaf, .last_leaf = prior->last_leaf,
        .frame = {.next = &prior->frame, .step = 1, .site_id = site_id},
        .cause_count = prior->cause_count,
    };
    cold_err_copy_pair((char*)(view + 1), code, msg, &view->frame.code, &view->frame.message);
    return (keel_cold_err_t)(uintptr_t)view;
}

/* Each occurrence needs its own cursor links. Its text and fields still live
 * in the source packet, whose blocks will be transferred once. */
static cold_err_branch_t* cold_err_copy_branch(cold_err_packet_t* packet, const cold_err_view_t* view) {
    size_t size = sizeof(cold_err_branch_t);
    for (const cold_err_frame_t* frame = &view->frame; frame != view->last_leaf; frame = frame->next) {
        if (size > SIZE_MAX - sizeof(*frame)) return NULL;
        size += sizeof(*frame);
    }
    cold_err_branch_t* branch = cold_err_try_alloc(packet, size);
    if (!branch) return NULL;
    branch->next = NULL;
    branch->view = *view;
    branch->view.packet = packet;
    branch->view.next_cause = 0;
    const cold_err_frame_t* frame = &view->frame;
    cold_err_frame_t* copy = &branch->view.frame;
    cold_err_frame_t* descendant = branch->descendants;
    for (;;) {
        if (frame == view->first_leaf) branch->view.first_leaf = copy;
        if (frame == view->last_leaf) break;
        frame = frame->next;
        copy->next = descendant++;
        copy = copy->next;
        *copy = *frame;
    }
    branch->view.last_leaf = copy;
    copy->next = NULL;
    copy->step = 0;
    copy->next_task_cause = false;
    return branch;
}

keel_cold_err_t keel_cold_err_next_cause(keel_cold_err_t h) {
    return cold_err_view(h)->next_cause;
}

void keel_cold_err_link_cause(keel_cold_err_t previous, keel_cold_err_t next) {
    cold_err_view(previous)->next_cause = next;
}

typedef struct {
    const keel_cold_err_t* items;
    size_t count;
    keel_cold_err_t linked;
} cold_err_children_t;

static cold_err_view_t* cold_err_next_child(cold_err_children_t* children) {
    if (children->linked) {
        cold_err_view_t* child = cold_err_view(children->linked);
        children->linked = child->next_cause;
        return child;
    }
    while (children->count) {
        keel_cold_err_t handle = *children->items++;
        --children->count;
        if (handle) return cold_err_view(handle);
    }
    return NULL;
}

static void cold_err_clear_seen(cold_err_children_t children) {
    for (cold_err_view_t* child; (child = cold_err_next_child(&children));) {
        child->packet->aggregate_seen = false;
    }
}

static keel_cold_err_t cold_err_aggregate(const char* code, const char* msg, uint32_t site_id,
                                          cold_err_children_t children, bool task_group) {
    keel_cold_err_t handle = keel_cold_err_new(code, msg, site_id);
    if (!handle) return 0;
    cold_err_view_t* root = cold_err_view(handle);
    cold_err_packet_t* packet = root->packet;
    cold_err_branch_t* copies = NULL;
    cold_err_branch_t** next_copy = &copies;
    int64_t pins = 0;
    const char* failure = "cold error branch allocation failed";
    // Resolve all inputs before transferring any packet, including guarded
    // views whose storage has already passed through another aggregate.
    cold_err_children_t inputs = children;
    for (cold_err_view_t* child; (child = cold_err_next_child(&inputs));) {
        child->packet = cold_err_owner(child->packet);
    }
    // Prepare copies before changing any of the input frame links or block lists.
    inputs = children;
    for (cold_err_view_t* child; (child = cold_err_next_child(&inputs));) {
        cold_err_packet_t* source = child->packet;
        if (!source->aggregate_seen) {
            if (source->pins > INT64_MAX - pins) {
                failure = "cold error pin count overflow";
                goto fail;
            }
            pins += source->pins;
        }
        // An existing successor may be inside another guarded view. Fork the
        // frame links before attaching this branch to a different sibling.
        if (source->aggregate_seen || child->last_leaf->next) {
            cold_err_branch_t* copy = cold_err_copy_branch(packet, child);
            if (!copy) goto fail;
            *next_copy = copy;
            next_copy = &copy->next;
        }
        source->aggregate_seen = true;
    }

    packet->pins = pins;
    int64_t moved = 0;
    inputs = children;
    for (cold_err_view_t* child; (child = cold_err_next_child(&inputs));) {
        cold_err_packet_t* source = child->packet;
        bool use_copy = !source->blocks || child->last_leaf->next;
        if (source->blocks) {
            packet->tail->next = source->blocks;
            packet->tail = source->tail;
            source->blocks = NULL;
            source->owner = packet;
            source->pins = 0;
            ++moved;
        }
        if (use_copy) {
            child = &copies->view;
            copies = copies->next;
        }

        if (!root->frame.next) {
            root->frame.next = &child->frame;
            root->frame.step = 1;
            root->frame.next_task_cause = task_group;
            root->first_leaf = child->first_leaf;
        } else {
            root->last_leaf->next = &child->frame;
            root->last_leaf->step = 1 - root->last_leaf_depth;
            root->last_leaf->next_task_cause = task_group;
        }
        if (root->depth <= child->depth) root->depth = child->depth + 1;
        root->last_leaf = child->last_leaf;
        root->last_leaf_depth = child->last_leaf_depth + 1;
        ++root->cause_count;
    }
    cold_err_clear_seen(children);
    if (moved) keel_rt_atomic_sub(&cold_err_live, moved, memory_order_relaxed);
    return handle;

fail:
    cold_err_clear_seen(children);
    keel_cold_err_free(handle);
    keel_trap(failure);
    return 0;
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_aggregate(
        const char* code, const char* msg, uint32_t site_id,
        const keel_cold_err_t* children, size_t count) {
    return cold_err_aggregate(code, msg, site_id, (cold_err_children_t){.items = children, .count = count}, false);
}

static void cold_err_free_causes(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    for (keel_cold_err_t cause = *(const keel_cold_err_t*)ctx; cause;) {
        keel_cold_err_t next = keel_cold_err_next_cause(cause);
        keel_cold_err_free(cause);
        cause = next;
    }
}

keel_cold_err_t keel_cold_err_group(keel_cold_err_t causes) {
    keel_cleanup_node_t cleanup;
    keel_cleanup_push(&cleanup, KEEL_CLEANUP_KIND_USING, cold_err_free_causes, &causes);
    keel_cold_err_t group = cold_err_aggregate("TASK_FAILED", "multiple tasks failed", 0,
                                               (cold_err_children_t){.linked = causes}, true);
    keel_cleanup_pop(&cleanup);
    if (!group) cold_err_free_causes(&causes, KEEL_CLEANUP_ERROR);
    return group;
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_with_field(keel_cold_err_t h, const char* key, const char* val, bool opaque) {
    if (!h) return h;
    if (!key) key = "";
    if (opaque) val = "[REDACTED]";
    if (!val) val = "";
    struct field_record {
        cold_err_view_t view;
        cold_err_field_t field;
    };
    size_t size = cold_err_record_size(sizeof(struct field_record), key, val);
    if (!size) return 0;
    cold_err_view_t* prior = cold_err_view(h);
    struct field_record* record = cold_err_alloc(prior->packet, size);
    if (!record) return 0;
    record->view = *prior;
    record->view.formatted = NULL;
    record->view.json = NULL;
    record->view.next_cause = 0;
    if (prior->last_leaf == &prior->frame) {
        record->view.first_leaf = &record->view.frame;
        record->view.last_leaf = &record->view.frame;
    }
    record->field = (cold_err_field_t){.next = prior->frame.fields, .opaque = opaque};
    cold_err_copy_pair((char*)(record + 1), key, val, &record->field.key, &record->field.value);
    record->view.frame.fields = &record->field;
    return (keel_cold_err_t)(uintptr_t)&record->view;
}

#if !defined(KOVA_RT_PURE_COLD_VIEW)
KEEL_WASM_ABI const char* keel_cold_err_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.code : "";
}

KEEL_WASM_ABI const char* keel_cold_err_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.message : "";
}

KEEL_WASM_ABI const char* keel_cold_err_root_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->first_leaf->code : "";
}

KEEL_WASM_ABI const char* keel_cold_err_root_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->first_leaf->message : "";
}

KEEL_WASM_ABI int64_t keel_cold_err_depth(keel_cold_err_t h) { return h ? cold_err_view(h)->depth : 0; }

KEEL_WASM_ABI int64_t keel_cold_err_cause_count(keel_cold_err_t h) {
    return h ? cold_err_view(h)->cause_count : 0;
}

static const cold_err_frame_t* cold_err_frame(keel_cold_err_cursor_t cursor) {
    return (const cold_err_frame_t*)(uintptr_t)cursor;
}

KEEL_WASM_ABI keel_cold_err_cursor_t keel_cold_err_first_frame(keel_cold_err_t h) {
    return h ? (keel_cold_err_cursor_t)(uintptr_t)&cold_err_view(h)->frame : 0;
}

KEEL_WASM_ABI keel_cold_err_cursor_t keel_cold_err_next_frame(keel_cold_err_t h, keel_cold_err_cursor_t cursor) {
    const cold_err_frame_t* frame = cold_err_frame(cursor);
    if (!h || !frame || frame == cold_err_view(h)->last_leaf) return 0;
    return (keel_cold_err_cursor_t)(uintptr_t)frame->next;
}

KEEL_WASM_ABI int64_t keel_cold_err_frame_step(keel_cold_err_cursor_t cursor) {
    return cold_err_frame(cursor)->step;
}

KEEL_WASM_ABI const char* keel_cold_err_frame_code(keel_cold_err_cursor_t cursor) {
    return cold_err_frame(cursor)->code;
}

KEEL_WASM_ABI const char* keel_cold_err_frame_message(keel_cold_err_cursor_t cursor) {
    return cold_err_frame(cursor)->message;
}

KEEL_WASM_ABI uint32_t keel_cold_err_frame_site_id(keel_cold_err_cursor_t cursor) {
    return cold_err_frame(cursor)->site_id;
}

KEEL_WASM_ABI bool keel_cold_err_has_code(keel_cold_err_t h, const char* code) {
    if (!h || !code) return false;
    cold_err_view_t* view = cold_err_view(h);
    for (const cold_err_frame_t* frame = &view->frame; frame; frame = frame->next) {
        if (strcmp(frame->code, code) == 0) return true;
        if (frame == view->last_leaf) break;
    }
    return false;
}
typedef struct {
    char* data;
    size_t len;
    bool overflow;
} cold_err_render_t;

static void cold_err_write(cold_err_render_t* out, const char* text, size_t len) {
    if (len >= SIZE_MAX - out->len) {
        out->overflow = true;
        return;
    }
    if (out->data) memcpy(out->data + out->len, text, len);
    out->len += len;
}

static void cold_err_append(cold_err_render_t* out, const char* text) {
    cold_err_write(out, text, strlen(text));
}

static void cold_err_number(cold_err_render_t* out, uint32_t value) {
    char digits[10];
    size_t i = sizeof(digits);
    do {
        digits[--i] = (char)('0' + value % 10);
        value /= 10;
    } while (value);
    cold_err_write(out, digits + i, sizeof(digits) - i);
}

static void cold_err_text(cold_err_render_t* out, const char* text, bool json) {
    static const char hex[] = "0123456789abcdef";
    if (json) cold_err_append(out, "\"");
    const char* start = text;
    for (; *text; ++text) {
        unsigned char byte = (unsigned char)*text;
        if (byte >= 32 && byte != '\\' && (!json || byte != '"')) continue;
        cold_err_write(out, start, (size_t)(text - start));
        char escaped[] = {'\\', (char)byte};
        char control[] = {'\\', 'u', '0', '0', hex[byte >> 4], hex[byte & 15]};
        if (byte < 32) cold_err_write(out, control, sizeof(control));
        else cold_err_write(out, escaped, sizeof(escaped));
        start = text + 1;
    }
    cold_err_write(out, start, (size_t)(text - start));
    if (json) cold_err_append(out, "\"");
}

static void cold_err_render_ascii(const cold_err_view_t* view, cold_err_render_t* out) {
    int64_t depth = 0;
    bool task_cause = false;
    for (const cold_err_frame_t* frame = &view->frame; frame;
         depth += frame->step, task_cause = frame->next_task_cause, frame = frame->next) {
        if (frame != &view->frame) cold_err_append(out, "\n");
        for (int64_t i = 0; i < depth; ++i) cold_err_append(out, "  ");
        if (task_cause) cold_err_append(out, "caused by: ");
        cold_err_append(out, "[");
        cold_err_text(out, frame->code, false);
        cold_err_append(out, "] ");
        cold_err_text(out, frame->message, false);
        for (const cold_err_field_t* field = frame->fields; field; field = field->next) {
            cold_err_append(out, field == frame->fields ? " (" : ", ");
            if (field->key && *field->key) {
                cold_err_text(out, field->key, false);
                cold_err_append(out, "=");
            }
            cold_err_text(out, field->value, false);
        }
        if (frame->fields) cold_err_append(out, ")");
        cold_err_append(out, " @ ");
        cold_err_number(out, frame->site_id);
        if (frame == view->last_leaf) break;
    }
}

static void cold_err_render_json(const cold_err_view_t* view, cold_err_render_t* out) {
    int64_t depth = 0;
    for (const cold_err_frame_t* frame = &view->frame; frame;) {
        cold_err_append(out, "{\"code\":");
        cold_err_text(out, frame->code, true);
        cold_err_append(out, ",\"message\":");
        cold_err_text(out, frame->message, true);
        cold_err_append(out, ",\"site_id\":");
        cold_err_number(out, frame->site_id);
        cold_err_append(out, ",\"fields\":[");
        for (const cold_err_field_t* field = frame->fields; field; field = field->next) {
            if (field != frame->fields) cold_err_append(out, ",");
            cold_err_append(out, "{\"key\":");
            if (field->key) cold_err_text(out, field->key, true);
            else cold_err_append(out, "null");
            cold_err_append(out, ",\"value\":");
            cold_err_text(out, field->value, true);
            cold_err_append(out, field->opaque ? ",\"opaque\":true}" : ",\"opaque\":false}");
        }
        cold_err_append(out, "],\"causes\":[");
        const cold_err_frame_t* next = frame == view->last_leaf ? NULL : frame->next;
        int64_t step = next ? frame->step : -depth;
        if (step <= 0) {
            for (int64_t i = step; i <= 0; ++i) cold_err_append(out, "]}");
            if (next) cold_err_append(out, ",");
        }
        depth += step;
        frame = next;
    }
}

static const char* cold_err_format(keel_cold_err_t h, bool json) {
    if (!h) return json ? "null" : "";
    cold_err_view_t* view = cold_err_view(h);
    const char** cached = json ? &view->json : &view->formatted;
    if (*cached) return *cached;
    void (*render)(const cold_err_view_t*, cold_err_render_t*) = json ? cold_err_render_json : cold_err_render_ascii;
    cold_err_render_t out = {0};
    render(view, &out);
    if (out.overflow) {
        keel_trap("cold error format overflow");
        return "";
    }
    out.data = cold_err_alloc(view->packet, out.len + 1);
    if (!out.data) return "";
    out.len = 0;
    render(view, &out);
    out.data[out.len] = '\0';
    *cached = out.data;
    return *cached;
}

KEEL_WASM_ABI const char* keel_cold_err_format_chain(keel_cold_err_t h) { return cold_err_format(h, false); }
KEEL_WASM_ABI const char* keel_cold_err_format_json(keel_cold_err_t h) { return cold_err_format(h, true); }
#else
uintptr_t kova_cold_allocate_format(void* packet, size_t size) {
    return (uintptr_t)cold_err_alloc(packet, size);
}
#endif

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
    keel_rt_atomic_sub(&cold_err_live, 1, memory_order_relaxed);
}

KEEL_WASM_ABI int64_t keel_cold_err_live_count(void) {
    return keel_rt_atomic_load(&cold_err_live, memory_order_relaxed);
}
