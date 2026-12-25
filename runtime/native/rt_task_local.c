#include "kova/runtime/rt_types.h"
#include "kova/runtime/rt_sim.h"
#include "rt_task_local_internal.h"

#if defined(__wasm__)
#include "rt_wasm_internal.h"
#else
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_conc.h"
#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_wasm.h"
#include "task_envelope.h"
#include <stdlib.h>
#include <string.h>
#endif
#include <stdatomic.h>

/* A carrier owns one reference to its head. Each immutable snapshot owns
 * its predecessor, so children never reference another carrier's stack. */
struct keel_task_local {
    keel_task_local_t* previous;
    keel_cleanup_node_t cleanup;
    _Atomic size_t refs;
    int64_t id;
    int64_t owned_buffer;
    uint64_t owned_sim_chaos;
    size_t size;
    size_t field_count;
#if !defined(__wasm__)
    uint64_t previous_id[2];
#endif
    _Alignas(size_t) uint8_t bytes[];
};

#if defined(__wasm__)
KEEL_WASM_ABI uint64_t keel_task_deadline_ns(void) { return 0; }
#else
KEEL_WASM_ABI bool keel_task_is_cancelled(void) {
    const keel_cancel_state_t* cancel = keel_task_ambient_cancel();
    if (cancel &&
        (keel_cancel_is_canceled(cancel) ||
         (cancel->deadline_ns > 0 && keel_monotonic_now_ns() >= (uint64_t)cancel->deadline_ns))) {
        return true;
    }
    return keel_task_is_canceled();
}
#endif

static _Atomic int64_t next_id = 7; /* std.task reserves IDs 1 through 6. */

KEEL_WASM_ABI int64_t keel_task_local_create(void) {
    int64_t id = atomic_fetch_add_explicit(&next_id, 1, memory_order_relaxed);
    if (id <= 0) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local identities exhausted"));
    return id;
}

keel_task_local_t* keel_task_local_retain(keel_task_local_t* local) {
    if (local) atomic_fetch_add_explicit(&local->refs, 1, memory_order_relaxed);
    return local;
}

enum {
    KOVA_SIM_CHAOS_CELL_BYTES = 128,
    KOVA_SIM_CHAOS_CELL_REFS_OFFSET = 112,
    CHAOS_CELL_LOCK_OFFSET = 120,
};
_Static_assert(sizeof(keel_sim_chaos_t) <= KOVA_SIM_CHAOS_CELL_REFS_OFFSET,
               "keel_sim_chaos_t overlaps refcount slot");
_Static_assert(CHAOS_CELL_LOCK_OFFSET == KOVA_SIM_CHAOS_CELL_REFS_OFFSET + 8,
               "CHAOS_CELL_LOCK_OFFSET must immediately follow refcount");
_Static_assert(CHAOS_CELL_LOCK_OFFSET + 8 <= KOVA_SIM_CHAOS_CELL_BYTES,
               "CHAOS_CELL_LOCK_OFFSET exceeds cell size");

static bool kova_is_scoped_sim_slot(int64_t id) {
    return id == INT64_C(-3427233789087509925) ||
           id == INT64_C(-3682463911823279824) ||
           id == INT64_C(-985345394638228829);
}

static uint64_t kova_parse_signed_handle(const uint8_t* bytes, size_t size) {
    if (!bytes || size == 0) return 0;
    size_t i = 0;
    bool neg = false;
    if (bytes[0] == (uint8_t)'-') {
        neg = true;
        i = 1;
        if (size == 1) return 0;
    }
    uint64_t acc = 0;
    for (; i < size; ++i) {
        uint8_t ch = bytes[i];
        if (ch < (uint8_t)'0' || ch > (uint8_t)'9') return 0;
        acc = acc * UINT64_C(10) + (uint64_t)(ch - (uint8_t)'0');
    }
    return neg ? (UINT64_C(0) - acc) : acc;
}

KEEL_WASM_ABI uint64_t kova_sim_chaos_cell_alloc(void) {
    uint8_t* raw = (uint8_t*)malloc(KOVA_SIM_CHAOS_CELL_BYTES);
    if (!raw) return 0;
    memset(raw, 0, KOVA_SIM_CHAOS_CELL_BYTES);
    KEEL_RT_ATOMIC(uint64_t)* refs = (KEEL_RT_ATOMIC(uint64_t)*)(raw + KOVA_SIM_CHAOS_CELL_REFS_OFFSET);
    keel_rt_atomic_init(refs, UINT64_C(1));
    return ((uint64_t)(uintptr_t)raw) | UINT64_C(1);
}

KEEL_WASM_ABI void kova_sim_chaos_cell_retain(uint64_t handle) {
    if (handle <= UINT64_C(1) || (handle & UINT64_C(1)) == 0) return;
    uint8_t* raw = (uint8_t*)(uintptr_t)(handle - UINT64_C(1));
    KEEL_RT_ATOMIC(uint64_t)* refs = (KEEL_RT_ATOMIC(uint64_t)*)(raw + KOVA_SIM_CHAOS_CELL_REFS_OFFSET);
    keel_rt_atomic_add(refs, UINT64_C(1), memory_order_relaxed);
}

KEEL_WASM_ABI void kova_sim_chaos_cell_release(uint64_t handle) {
    if (handle <= UINT64_C(1) || (handle & UINT64_C(1)) == 0) return;
    uint8_t* raw = (uint8_t*)(uintptr_t)(handle - UINT64_C(1));
    KEEL_RT_ATOMIC(uint64_t)* refs = (KEEL_RT_ATOMIC(uint64_t)*)(raw + KOVA_SIM_CHAOS_CELL_REFS_OFFSET);
    if (keel_rt_atomic_sub(refs, UINT64_C(1), memory_order_acq_rel) == UINT64_C(1)) {
        free(raw);
    }
}

void keel_task_local_release(keel_task_local_t* local) {
    while (local && atomic_fetch_sub_explicit(&local->refs, 1, memory_order_acq_rel) == 1) {
        keel_task_local_t* previous = local->previous;
        if (local->owned_buffer) keel_buf_free(local->owned_buffer);
        if (local->owned_sim_chaos) kova_sim_chaos_cell_release(local->owned_sim_chaos);
        free(local);
        local = previous;
    }
}

enum {
    TASK_LOCAL_TRACE = 1,
    TASK_LOCAL_REQUEST = 2,
    TASK_LOCAL_SPAN = 5,
    TASK_LOCAL_LOG_FIELDS = 6,
};

#if !defined(__wasm__)
static bool parse_id(const uint8_t* bytes, uint64_t* value) {
    uint64_t bits = 0;
    for (unsigned i = 0; i < 16; ++i) {
        uint8_t byte = bytes[i];
        unsigned digit;
        if (byte >= '0' && byte <= '9') digit = byte - '0';
        else if (byte >= 'a' && byte <= 'f') digit = byte - 'a' + 10;
        else return false;
        bits = (bits << 4) | digit;
    }
    *value = bits;
    return true;
}

static void format_id(uint8_t* bytes, uint64_t bits) {
    static const char digits[] = "0123456789abcdef";
    for (unsigned i = 16; i > 0; --i) {
        bytes[i - 1] = digits[bits & 15u];
        bits >>= 4;
    }
}

static bool is_envelope_id(int64_t id) { return id == TASK_LOCAL_TRACE || id == TASK_LOCAL_SPAN; }

static void restore_envelope_id(const keel_task_local_t* local) {
    if (!is_envelope_id(local->id)) return;
    const keel_task_envelope_64b_t* envelope = keel_obs_task_envelope_current();
    if (local->id == TASK_LOCAL_TRACE)
        keel_obs_task_trace_set(local->previous_id[0], local->previous_id[1], envelope->span_id);
    else
        keel_obs_task_trace_set(envelope->trace_id_hi, envelope->trace_id_lo, local->previous_id[0]);
}

static bool read_envelope_id(int64_t id, keel_str_t* out) {
    const keel_task_envelope_64b_t* envelope = keel_obs_task_envelope_current();
    uint8_t bytes[32];
    if (id == TASK_LOCAL_TRACE && (envelope->trace_id_hi || envelope->trace_id_lo)) {
        format_id(bytes, envelope->trace_id_hi);
        format_id(bytes + 16, envelope->trace_id_lo);
        keel_str_value_copy(out, bytes, 32, 0);
        return true;
    }
    if (id == TASK_LOCAL_SPAN && envelope->span_id) {
        format_id(bytes, envelope->span_id);
        keel_str_value_copy(out, bytes, 16, 0);
        return true;
    }
    return false;
}
#endif

static void restore_local(void* context, keel_cleanup_reason_t reason);

static keel_task_local_t* current_local(void) {
#if defined(__wasm__)
    /* The waker switches the cleanup chain with the suspended frame. */
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev)
        if (node->fn == restore_local) return node->ctx;
    return NULL;
#else
    return *keel_task_local_current();
#endif
}

static void restore_local(void* context, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_task_local_t* local = context;
#if !defined(__wasm__)
    keel_task_local_t** current = keel_task_local_current();
    if (*current != local) keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local scope out of order"));
    *current = keel_task_local_retain(local->previous);
    restore_envelope_id(local);
#endif
    keel_task_local_release(local);
}

static keel_task_local_t* push_local(int64_t id, size_t size) {
    if (size > SIZE_MAX - sizeof(keel_task_local_t))
        keel_trap(KEEL_RT_TRAP_TEXT("task-local value too large"));
    keel_task_local_t* local = malloc(sizeof(*local) + size);
    if (!local) keel_trap(KEEL_RT_TRAP_TEXT("task-local allocation failed"));
#if defined(__wasm__)
    local->previous = keel_task_local_retain(current_local());
#else
    keel_task_local_t** current = keel_task_local_current();
    local->previous = *current;
    *current = local;
#endif
    local->id = id;
    local->owned_buffer = 0;
    local->owned_sim_chaos = 0;
    local->size = size;
    local->field_count = 0;
    atomic_init(&local->refs, 1);
    keel_cleanup_push(&local->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, restore_local, local);
    return local;
}

#if !defined(__wasm__)
static keel_task_local_t* push_envelope_id(int64_t id, const uint8_t* bytes, size_t size) {
    uint64_t first, second;
    if (id == TASK_LOCAL_TRACE) {
        if (size != 32 || !parse_id(bytes, &first) || !parse_id(bytes + 16, &second) ||
            !(first || second)) return NULL;
    } else {
        if (size != 16 || !parse_id(bytes, &first) || !first) return NULL;
    }

    // The envelope owns the active IDs. The cleanup node only saves the
    // previous value of the identifier this binding shadows.
    const keel_task_envelope_64b_t* envelope = keel_obs_task_envelope_current();
    keel_task_local_t* local = push_local(id, 0);
    if (id == TASK_LOCAL_TRACE) {
        local->previous_id[0] = envelope->trace_id_hi;
        local->previous_id[1] = envelope->trace_id_lo;
        keel_obs_task_trace_set(first, second, envelope->span_id);
    } else {
        local->previous_id[0] = envelope->span_id;
        keel_obs_task_trace_set(envelope->trace_id_hi, envelope->trace_id_lo, first);
    }
    return local;
}
#endif

KEEL_WASM_ABI int64_t keel_task_local_push(int64_t id, int64_t value_address) {
    const keel_str_t* value = (const keel_str_t*)(intptr_t)value_address;
    if (!value) return 0;
    const size_t size = keel_str_len(*value);
#if !defined(__wasm__)
    if (is_envelope_id(id)) return (int64_t)(intptr_t)push_envelope_id(id, keel_str_data(value), size);
#endif
    keel_task_local_t* local = push_local(id, size);
    if (size) memcpy(local->bytes, keel_str_data(value), size);
    if (size && kova_is_scoped_sim_slot(id)) {
        uint64_t handle = kova_parse_signed_handle(local->bytes, size);
        if ((handle & UINT64_C(1)) != 0) {
            kova_sim_chaos_cell_retain(handle);
            local->owned_sim_chaos = handle;
        }
    }
    return (int64_t)(intptr_t)local;
}

KEEL_WASM_ABI int64_t keel_task_local_push_owned_buffer(int64_t id, int64_t value_address,
                                                         int64_t buffer) {
    const int64_t binding = keel_task_local_push(id, value_address);
    if (!binding) {
        if (buffer) keel_buf_free(buffer);
        return 0;
    }
    ((keel_task_local_t*)(intptr_t)binding)->owned_buffer = buffer;
    return binding;
}

KEEL_WASM_ABI void keel_task_local_pop(int64_t binding) {
    if (!binding) return;  // A rejected binding installed no scope.
    keel_task_local_t* local = (keel_task_local_t*)(intptr_t)binding;
    if (current_local() != local)
        keel_rt_fatal_trap(KEEL_RT_TRAP_TEXT("task-local scope out of order"));
    keel_cleanup_pop(&local->cleanup);
    restore_local(local, KEEL_CLEANUP_NORMAL);
}

static const keel_task_local_t* find_local(int64_t id) {
    for (const keel_task_local_t* local = current_local(); local; local = local->previous)
        if (local->id == id) return local;
    return NULL;
}

KEEL_WASM_ABI bool keel_task_local_get(int64_t id, int64_t out_address) {
    keel_str_t* out = (keel_str_t*)(intptr_t)out_address;
    if (!out) return false;
#if !defined(__wasm__)
    if (is_envelope_id(id)) return read_envelope_id(id, out);
#endif
    const keel_task_local_t* local = find_local(id);
    if (!local) return false;
    keel_str_value_copy(out, local->bytes, local->size, 0);
    return true;
}

KEEL_WASM_ABI int64_t keel_obs_task_request_scratch(void) {
    keel_str_t* slot = malloc(sizeof(*slot));
    if (!slot) keel_trap(KEEL_RT_TRAP_TEXT("task request scratch allocation failed"));
    return (int64_t)(intptr_t)slot;
}

KEEL_WASM_ABI void keel_obs_task_request_scratch_free(int64_t address) { free((void*)(intptr_t)address); }

KEEL_WASM_ABI bool keel_obs_task_request_get(int64_t address) {
    return keel_task_local_get(TASK_LOCAL_REQUEST, address);
}

KEEL_WASM_ABI int64_t keel_obs_task_request_push(int64_t address) {
    return keel_task_local_push(TASK_LOCAL_REQUEST, address);
}

/* Native snapshot rows contain scalar values and offsets into the owned
 * byte tail. No task inherits a pointer into its parent's string arena. */
typedef struct {
    keel_str_t key;
    keel_str_t text;
    int64_t number;
    int64_t kind;
} scoped_log_field_io_t;

typedef struct {
    int64_t kind;
    int64_t number;
    size_t offset;
    size_t key_size;
    size_t text_size;
} scoped_log_field_t;

KEEL_WASM_ABI int64_t keel_task_log_fields_push(int64_t address, int64_t count) {
    if (count < 0 || (uint64_t)count > SIZE_MAX / sizeof(scoped_log_field_t))
        keel_trap(KEEL_RT_TRAP_TEXT("too many task-local log fields"));
    const scoped_log_field_io_t* input = (const scoped_log_field_io_t*)(intptr_t)address;
    if (count > 0 && !input) return 0;
    size_t offset = (size_t)count * sizeof(scoped_log_field_t);
    size_t size = offset;
    for (int64_t i = 0; i < count; ++i) {
        size_t key_size = keel_str_len(input[i].key);
        size_t text_size = keel_str_len(input[i].text);
        if (key_size > SIZE_MAX - size || text_size > SIZE_MAX - size - key_size)
            keel_trap(KEEL_RT_TRAP_TEXT("task-local log fields too large"));
        size += key_size + text_size;
    }

    keel_task_local_t* local = push_local(TASK_LOCAL_LOG_FIELDS, size);
    local->field_count = (size_t)count;
    for (int64_t i = 0; i < count; ++i) {
        const scoped_log_field_t field = {
            input[i].kind, input[i].number, offset,
            keel_str_len(input[i].key), keel_str_len(input[i].text),
        };
        memcpy(local->bytes + i * sizeof(field), &field, sizeof(field));
        if (field.key_size) memcpy(local->bytes + offset, keel_str_data(&input[i].key), field.key_size);
        offset += field.key_size;
        if (field.text_size) memcpy(local->bytes + offset, keel_str_data(&input[i].text), field.text_size);
        offset += field.text_size;
    }
    return (int64_t)(intptr_t)local;
}

KEEL_WASM_ABI int64_t keel_task_log_fields_count(void) {
    const keel_task_local_t* local = find_local(TASK_LOCAL_LOG_FIELDS);
    return local ? (int64_t)local->field_count : 0;
}

KEEL_WASM_ABI void keel_task_log_fields_read(int64_t address, int64_t count) {
    scoped_log_field_io_t* output = (scoped_log_field_io_t*)(intptr_t)address;
    if (!output) return;
    const keel_task_local_t* local = find_local(TASK_LOCAL_LOG_FIELDS);
    if (!local || count < 0 || (uint64_t)count != local->field_count)
        keel_trap(KEEL_RT_TRAP_TEXT("invalid task-local log field read"));
    for (int64_t i = 0; i < count; ++i) {
        scoped_log_field_t field;
        memcpy(&field, local->bytes + i * sizeof(field), sizeof(field));
        const uint8_t* key = local->bytes + field.offset;
        keel_str_value_copy(&output[i].key, key, field.key_size, 0);
        keel_str_value_copy(&output[i].text, key + field.key_size, field.text_size, 0);
        output[i].kind = field.kind;
        output[i].number = field.number;
    }
}
