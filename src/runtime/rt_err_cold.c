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
#include <stdlib.h>
#include <string.h>
#endif

/* Short error packets and their small extensions share a process-wide slab.
 * Larger records use dedicated blocks. The packet alone owns the block list. */
enum { COLD_CELL_SIZE = 256, COLD_SLAB_CELLS = 64 };

typedef struct cold_err_slab cold_err_slab_t;
typedef struct cold_err_block {
    struct cold_err_block* next;
    cold_err_slab_t* slab;
    _Alignas(max_align_t) unsigned char data[];
} cold_err_block_t;

struct cold_err_slab {
    cold_err_slab_t* next;
    cold_err_slab_t** link;
    cold_err_block_t* available;
    size_t used;
    _Alignas(max_align_t) unsigned char cells[COLD_SLAB_CELLS][COLD_CELL_SIZE];
};

_Static_assert(COLD_CELL_SIZE % _Alignof(max_align_t) == 0, "cold slabs must align every cell");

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
    const struct cold_err_frame* next;
    const cold_err_field_t* fields;
    const char* code;
    const char* message;
} cold_err_frame_t;

typedef struct cold_err_packet cold_err_packet_t;
typedef struct {
    cold_err_packet_t* packet;
    int64_t depth;
    cold_err_frame_t frame;
    const char* formatted;
} cold_err_view_t;

struct cold_err_packet {
    cold_err_view_t root;
    cold_err_block_t* blocks;
    keel_cold_err_t causes;
    keel_cold_err_t next_cause;
};

static cold_err_view_t* cold_err_view(keel_cold_err_t h) {
    return (cold_err_view_t*)(intptr_t)h;
}

static void* cold_err_alloc(cold_err_packet_t* packet, size_t size) {
    cold_err_block_t* block = cold_err_alloc_block(size);
    if (!block) {
        keel_trap("cold error allocation failed");
        return NULL;
    }
    cold_err_block_t* next = packet ? packet->blocks : NULL;
    if (!packet) packet = (void*)block->data;
    block->next = next;
    packet->blocks = block;
#if !defined(KEEL_WASM_MINIMAL)
    keel_alloc_track_domain_record(block->data, KEEL_ALLOC_TRACK_COLD_ERR, size);
#endif
    return block->data;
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

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_from_report(const char* code, const char* msg, const char* context) {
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
    packet->root = (cold_err_view_t){.packet = packet, .depth = 1};
    packet->causes = 0;
    packet->next_cause = 0;
    char* text = (char*)(packet + 1);
    if (context_size) {
        cold_err_field_t* field = (void*)text;
        char* value = (char*)(field + 1);
        memcpy(value, context, context_size);
        *field = (cold_err_field_t){.key = "", .value = value, .opaque = true};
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

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_new(const char* code, const char* msg) {
    return keel_cold_err_from_report(code, msg, NULL);
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_context(keel_cold_err_t h, const char* code, const char* msg) {
    if (!h) return keel_cold_err_new(code, msg);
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
    *view = (cold_err_view_t){.packet = prior->packet, .depth = prior->depth + 1};
    view->frame.next = &prior->frame;
    cold_err_copy_pair((char*)(view + 1), code, msg, &view->frame.code, &view->frame.message);
    return (keel_cold_err_t)(uintptr_t)view;
}

KEEL_WASM_ABI keel_cold_err_t keel_cold_err_with_field(keel_cold_err_t h, const char* key, const char* val, bool opaque) {
    if (!h) return h;
    if (!key) key = "";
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
    record->field = (cold_err_field_t){.next = prior->frame.fields, .opaque = opaque};
    cold_err_copy_pair((char*)(record + 1), key, val, &record->field.key, &record->field.value);
    record->view.frame.fields = &record->field;
    return (keel_cold_err_t)(uintptr_t)&record->view;
}

KEEL_WASM_ABI const char* keel_cold_err_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.code : "";
}

KEEL_WASM_ABI const char* keel_cold_err_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.message : "";
}

KEEL_WASM_ABI const char* keel_cold_err_root_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->packet->root.frame.code : "";
}

KEEL_WASM_ABI const char* keel_cold_err_root_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->packet->root.frame.message : "";
}

KEEL_WASM_ABI int64_t keel_cold_err_depth(keel_cold_err_t h) { return h ? cold_err_view(h)->depth : 0; }

keel_cold_err_t keel_cold_err_next_cause(keel_cold_err_t h) {
    return cold_err_view(h)->packet->next_cause;
}

void keel_cold_err_link_cause(keel_cold_err_t previous, keel_cold_err_t next) {
    cold_err_view(previous)->packet->next_cause = next;
}

keel_cold_err_t keel_cold_err_group(keel_cold_err_t causes) {
    keel_cold_err_t group = keel_cold_err_new("TASK_FAILED", "multiple tasks failed");
    cold_err_view(group)->packet->causes = causes;
    return group;
}

KEEL_WASM_ABI int64_t keel_cold_err_cause_count(keel_cold_err_t h) {
    if (!h) return 0;
    int64_t count = 0;
    for (keel_cold_err_t cause = cold_err_view(h)->packet->causes; cause;
         cause = keel_cold_err_next_cause(cause)) ++count;
    return count;
}

KEEL_WASM_ABI bool keel_cold_err_has_code(keel_cold_err_t h, const char* code) {
    if (!h || !code) return false;
    for (const cold_err_frame_t* frame = &cold_err_view(h)->frame; frame; frame = frame->next) {
        if (strcmp(frame->code, code) == 0) return true;
    }
    for (keel_cold_err_t cause = cold_err_view(h)->packet->causes; cause;
         cause = keel_cold_err_next_cause(cause)) {
        if (keel_cold_err_has_code(cause, code)) return true;
    }
    return false;
}

typedef struct {
    char* data;
    size_t len;
    bool overflow;
} cold_err_render_t;

static void cold_err_append(cold_err_render_t* out, const char* text) {
    size_t len = strlen(text);
    if (len >= SIZE_MAX - out->len) {
        out->overflow = true;
        return;
    }
    if (out->data) memcpy(out->data + out->len, text, len);
    out->len += len;
}

static void cold_err_render(const cold_err_frame_t* first, cold_err_render_t* out) {
    for (const cold_err_frame_t* frame = first; frame; frame = frame->next) {
        if (frame != first) cold_err_append(out, ": ");
        if (!frame->next) cold_err_append(out, "[ROOT] ");
        cold_err_append(out, frame->message);
        for (const cold_err_field_t* field = frame->fields; field; field = field->next) {
            cold_err_append(out, field == frame->fields ? " (" : ", ");
            if (!field->opaque) {
                cold_err_append(out, field->key);
                cold_err_append(out, "=");
            }
            cold_err_append(out, field->value);
        }
        if (frame->fields) cold_err_append(out, ")");
    }
}

static void cold_err_render_packet(const cold_err_view_t* view, cold_err_render_t* out) {
    cold_err_render(&view->frame, out);
    for (keel_cold_err_t cause = view->packet->causes; cause;
         cause = keel_cold_err_next_cause(cause)) {
        cold_err_append(out, "\n  caused by: ");
        cold_err_render_packet(cold_err_view(cause), out);
    }
}

KEEL_WASM_ABI const char* keel_cold_err_format_chain(keel_cold_err_t h) {
    if (!h) return "";
    cold_err_view_t* view = cold_err_view(h);
    if (view->formatted) return view->formatted;
    cold_err_render_t out = {0};
    cold_err_render_packet(view, &out);
    if (out.overflow) {
        keel_trap("cold error format overflow");
        return "";
    }
    out.data = cold_err_alloc(view->packet, out.len + 1);
    if (!out.data) return "";
    out.len = 0;
    cold_err_render_packet(view, &out);
    out.data[out.len] = '\0';
    view->formatted = out.data;
    return view->formatted;
}

KEEL_WASM_ABI void keel_cold_err_free(keel_cold_err_t h) {
    if (!h) return;
    cold_err_packet_t* packet = cold_err_view(h)->packet;
    for (keel_cold_err_t cause = packet->causes; cause;) {
        keel_cold_err_t next = keel_cold_err_next_cause(cause);
        keel_cold_err_free(cause);
        cause = next;
    }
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
