#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"
#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_wasm.h"
#include "keel/runtime/rt_audit_internal.h"

#if !defined(__wasm__)
#include "keel/runtime/rt_internal.h"
#include <locale.h>
#include <stdlib.h>
#include <string.h>
#endif

#if !defined(__wasm__)
const char* keel_json_format_f64(double value, int64_t address) {
    char* buffer = (char*)(uintptr_t)address;
#if defined(_WIN32)
    return _gcvt(value, 17, buffer);
#else
    return gcvt(value, 17, buffer);
#endif
}

const char* keel_json_decimal_point(void) { return localeconv()->decimal_point; }

double keel_json_parse_f64(const char* text) { return strtod(text, NULL); }
#endif

int64_t keel_str_address(const char* str) { return (int64_t)(uintptr_t)str; }

_Static_assert(sizeof(keel_str_t) == 24, "keel_str_t must be exactly 24 bytes");
_Static_assert(sizeof(keel_german_bytes_t) == 24, "German bytes must be exactly 24 bytes");
_Static_assert(_Alignof(keel_str_t) == 8, "German values must be 8-byte aligned");
_Static_assert(offsetof(keel_str_t, u.view.ptr) == 0, "data slot must start at byte 0");
_Static_assert(offsetof(keel_str_t, u.view.owner_island) == 8, "owner slot must start at byte 8");
_Static_assert(offsetof(keel_str_t, u.view.len) == 16, "view length must be at byte 16");
_Static_assert(offsetof(keel_str_t, u.sso.meta) == 23, "SSO tag must be at byte 23");
_Static_assert(offsetof(keel_str_t, u.view.meta) == 23, "view tag must be at byte 23");

static KEEL_RT_ATOMIC(keel_chunk_mgr_t*) process_text_arena;

static keel_chunk_mgr_t* text_root_arena(void) {
    keel_chunk_mgr_t* arena = keel_rt_atomic_load(&process_text_arena, memory_order_acquire);
    if (arena) return arena;
    keel_chunk_mgr_t* created = keel_chunk_mgr_create(INT64_MAX);
    if (!created) return NULL;
    if (keel_rt_atomic_cas(&process_text_arena, &arena, created,
                                                memory_order_acq_rel, memory_order_acquire)) {
        return created;
    }
    keel_chunk_mgr_dispose(created);
    return arena;
}

bool keel_utf8_validate(const uint8_t* s, size_t len) {
    if (!s && len) return false;
    size_t i = 0;
    while (i < len) {
        uint8_t c = s[i];
        if (c <= 0x7F) {
            i += 1;
        } else if ((c & 0xE0) == 0xC0) {
            if (i + 1 >= len || (s[i + 1] & 0xC0) != 0x80 || c < 0xC2) return false;
            i += 2;
        } else if ((c & 0xF0) == 0xE0) {
            if (i + 2 >= len || (s[i + 1] & 0xC0) != 0x80 || (s[i + 2] & 0xC0) != 0x80) return false;
            if ((c == 0xE0 && s[i + 1] < 0xA0) || (c == 0xED && s[i + 1] >= 0xA0)) return false;
            i += 3;
        } else if ((c & 0xF8) == 0xF0) {
            if (i + 3 >= len || c > 0xF4 || (s[i + 1] & 0xC0) != 0x80 ||
                (s[i + 2] & 0xC0) != 0x80 || (s[i + 3] & 0xC0) != 0x80) return false;
            if ((c == 0xF0 && s[i + 1] < 0x90) || (c == 0xF4 && s[i + 1] >= 0x90)) return false;
            i += 4;
        } else {
            return false;
        }
    }
    return true;
}

static bool is_utf8_boundary(const uint8_t* data, size_t len, size_t idx) {
    if (idx == 0 || idx == len) return true;
    if (idx > len) return false;
    return (data[idx] & 0xC0) != 0x80;
}

static keel_str_t inline_text(const uint8_t* data, size_t len) {
    keel_str_t out = {0};
    if (len) memcpy(out.u.sso.buf, data, len);
    out.u.sso.meta = (uint8_t)len;
    return out;
}

static keel_str_t text_view(const uint8_t* data, uint32_t len,
                            keel_chunk_mgr_t* owner, uint8_t tag) {
    return (keel_str_t){.u.view = {.ptr = data, .owner_island = owner, .len = len, .meta = tag}};
}

static keel_str_t copy_text(const uint8_t* data, size_t len, keel_chunk_mgr_t* arena, bool* ok) {
    if (ok) *ok = false;
    if (len == SIZE_MAX || len > UINT32_MAX || (!data && len)) return (keel_str_t){0};
    if (len <= KEEL_STR_INLINE_CAP) {
        if (ok) *ok = true;
        return inline_text(data, len);
    }
    if (!arena) arena = text_root_arena();
    uint8_t* copy = arena ? keel_mem_scoped_alloc(arena, len + 1, 16) : NULL;
    if (!copy) return (keel_str_t){0};
    memcpy(copy, data, len);
    copy[len] = 0;
    if (ok) *ok = true;
    return text_view(copy, (uint32_t)len, arena, KEEL_STR_TAG_ISLAND);
}

keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok) {
    if (len > UINT32_MAX || !keel_utf8_validate(data, len)) {
        if (ok) *ok = false;
        return (keel_str_t){0};
    }
    return copy_text(data, len, keel_mem_scoped_arena(), ok);
}

keel_str_t keel_str_from_static(const char* lit, size_t len) {
    if (!lit || len > UINT32_MAX) {
        keel_trap("invalid static string");
        return (keel_str_t){0};
    }
    return text_view((const uint8_t*)lit, (uint32_t)len, NULL, KEEL_STR_TAG_STATIC);
}

keel_str_t keel_str_evacuate(keel_str_t s, keel_chunk_mgr_t* dst_island) {
    if (!keel_str_is_island(s)) return s;
    bool ok;
    keel_str_t copy = copy_text(s.u.view.ptr, s.u.view.len, dst_island, &ok);
    if (!ok) keel_trap("string evacuation allocation failed");
    return copy;
}

keel_str_t keel_str_retain(keel_str_t s) { return s; }
void keel_str_release(keel_str_t s) { (void)s; }

bool keel_str_is_sso(keel_str_t s) {
    return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_SSO;
}

bool keel_str_is_static(keel_str_t s) {
    return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_STATIC;
}

bool keel_str_is_island(keel_str_t s) {
    return (s.u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_ISLAND;
}

size_t keel_str_len(keel_str_t s) {
    return keel_str_is_sso(s) ? (size_t)(s.u.sso.meta & 0x3f) : s.u.view.len;
}

const uint8_t* keel_str_data(const keel_str_t* s) {
    return (s->u.sso.meta & KEEL_STR_TAG_MASK) == KEEL_STR_TAG_SSO ? s->u.sso.buf : s->u.view.ptr;
}

keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok) {
    size_t len = keel_str_len(s);
    const uint8_t* ptr = keel_str_data(&s);
    if (start > end || end > len || !is_utf8_boundary(ptr, len, start) || !is_utf8_boundary(ptr, len, end)) {
        if (ok) *ok = false;
        return (keel_str_t){0};
    }
    if (ok) *ok = true;
    size_t sub_len = end - start;
    if (sub_len <= KEEL_STR_INLINE_CAP) return inline_text(ptr + start, sub_len);
    s.u.view.ptr = ptr + start;
    s.u.view.len = (uint32_t)sub_len;
    return s;
}

bool keel_str_eq(keel_str_t a, keel_str_t b) {
    size_t len = keel_str_len(a);
    return len == keel_str_len(b) && (!len || memcmp(keel_str_data(&a), keel_str_data(&b), len) == 0);
}

keel_german_bytes_t keel_gbytes_from(const uint8_t* data, size_t len) {
    bool ok;
    keel_german_bytes_t out = copy_text(data, len, keel_mem_scoped_arena(), &ok);
    if (!ok) keel_trap("byte value allocation failed");
    return out;
}

keel_german_bytes_t keel_gbytes_evacuate(keel_german_bytes_t b, keel_chunk_mgr_t* dst_island) {
    return keel_str_evacuate(b, dst_island);
}

size_t keel_gbytes_len(keel_german_bytes_t b) { return keel_str_len(b); }
const uint8_t* keel_gbytes_data(const keel_german_bytes_t* b) { return keel_str_data(b); }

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

keel_cold_err_t keel_cold_err_from_report(const char* code, const char* msg, const char* context) {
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
    return (keel_cold_err_t)(uintptr_t)&packet->root;
}

keel_cold_err_t keel_cold_err_new(const char* code, const char* msg) {
    return keel_cold_err_from_report(code, msg, NULL);
}

keel_cold_err_t keel_cold_err_context(keel_cold_err_t h, const char* code, const char* msg) {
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

keel_cold_err_t keel_cold_err_with_field(keel_cold_err_t h, const char* key, const char* val, bool opaque) {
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

const char* keel_cold_err_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.code : "";
}

const char* keel_cold_err_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->frame.message : "";
}

const char* keel_cold_err_root_code(keel_cold_err_t h) {
    return h ? cold_err_view(h)->packet->root.frame.code : "";
}

const char* keel_cold_err_root_message(keel_cold_err_t h) {
    return h ? cold_err_view(h)->packet->root.frame.message : "";
}

int64_t keel_cold_err_depth(keel_cold_err_t h) { return h ? cold_err_view(h)->depth : 0; }

bool keel_cold_err_has_code(keel_cold_err_t h, const char* code) {
    if (!h || !code) return false;
    for (const cold_err_frame_t* frame = &cold_err_view(h)->frame; frame; frame = frame->next) {
        if (strcmp(frame->code, code) == 0) return true;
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

const char* keel_cold_err_format_chain(keel_cold_err_t h) {
    if (!h) return "";
    cold_err_view_t* view = cold_err_view(h);
    if (view->formatted) return view->formatted;
    cold_err_render_t out = {0};
    cold_err_render(&view->frame, &out);
    if (out.overflow) {
        keel_trap("cold error format overflow");
        return "";
    }
    out.data = cold_err_alloc(view->packet, out.len + 1);
    if (!out.data) return "";
    out.len = 0;
    cold_err_render(&view->frame, &out);
    out.data[out.len] = '\0';
    view->formatted = out.data;
    return view->formatted;
}

void keel_cold_err_free(keel_cold_err_t h) {
    if (!h) return;
    cold_err_block_t* block = cold_err_view(h)->packet->blocks;
    while (block) {
        cold_err_block_t* next = block->next;
        cold_err_free_block(block);
        block = next;
    }
    keel_rt_atomic_sub(&cold_err_live, 1, memory_order_relaxed);
}

int64_t keel_cold_err_live_count(void) {
    return keel_rt_atomic_load(&cold_err_live, memory_order_relaxed);
}

bool keel_collection_check_unpinned(uint32_t pin) {
    if (!pin) return true;
    keel_trap("collection mutation while iterator is pinned");
    return false;
}

void keel_collection_begin_pin(uint32_t* pin) {
    if (*pin == UINT32_MAX) {
        keel_trap("collection iterator pin overflow");
        return;
    }
    ++*pin;
}

void keel_collection_end_pin(uint32_t* pin) {
    if (!*pin) {
        keel_trap("collection iterator is not pinned");
        return;
    }
    --*pin;
}

void keel_collection_check_version(uint32_t version, uint32_t expected) {
    if (version != expected) keel_trap("collection changed during iteration");
}

void keel_vec_i64_init(keel_vec_i64_t* v) { *v = (keel_vec_i64_t){0}; }

void keel_vec_i64_free(keel_vec_i64_t* v) {
    if (!keel_collection_check_unpinned(v->iter_pin)) return;
    uint32_t version = v->version + (v->cap != 0);
    if (v->cap) keel_rt_audit_change_handles(-1);
    keel_rt_audit_free(v->data, v->cap * sizeof(*v->data));
    *v = (keel_vec_i64_t){.version = version};
}

static bool vec_i64_grow(keel_vec_i64_t* v, size_t need) {
    const size_t limit = SIZE_MAX / sizeof(*v->data);
    if (need > limit) return false;
    size_t cap = v->cap ? v->cap : 8;
    while (cap < need) cap = cap > limit / 2 ? need : cap * 2;
    int64_t* data = keel_rt_audit_realloc(v->data, v->cap * sizeof(*data), cap * sizeof(*data));
    if (!data) return false;
    if (!v->cap) keel_rt_audit_change_handles(1);
    v->data = data;
    v->cap = cap;
    return true;
}

bool keel_vec_i64_try_reserve(keel_vec_i64_t* v, size_t extra) {
    if (!keel_collection_check_unpinned(v->iter_pin) || extra > SIZE_MAX - v->len) return false;
    size_t need = v->len + extra;
    if (need <= v->cap) return true;
    if (!vec_i64_grow(v, need)) return false;
    ++v->version;
    return true;
}

bool keel_vec_i64_push(keel_vec_i64_t* v, int64_t val) {
    if (!keel_collection_check_unpinned(v->iter_pin)) return false;
    if (v->len == v->cap && !vec_i64_grow(v, v->len + 1)) return false;
    v->data[v->len++] = val;
    ++v->version;
    return true;
}

void keel_vec_i64_iter_begin(keel_vec_i64_t* v) { keel_collection_begin_pin(&v->iter_pin); }
void keel_vec_i64_iter_end(keel_vec_i64_t* v) { keel_collection_end_pin(&v->iter_pin); }
void keel_vec_i64_check_version(const keel_vec_i64_t* v, uint32_t expected) {
    keel_collection_check_version(v->version, expected);
}

static uint64_t keel_hash_i64(int64_t key, uint64_t seed) {
    uint64_t x = (uint64_t)key ^ seed;
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return x;
}

void keel_map_i64_init(keel_map_i64_t* m, uint64_t rng_seed) {
    memset(m, 0, sizeof(*m));
    m->seed = rng_seed ? rng_seed : 0x9e3779b97f4a7c15ULL;
}

void keel_map_i64_free(keel_map_i64_t* m) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return;
    uint32_t version = m->version + (m->cap != 0);
    if (m->cap) keel_rt_audit_change_handles(-1);
    keel_rt_audit_free(m->keys, m->cap * sizeof(*m->keys));
    keel_rt_audit_free(m->vals, m->cap * sizeof(*m->vals));
    keel_rt_audit_free(m->states, m->cap * sizeof(*m->states));
    *m = (keel_map_i64_t){.version = version};
}

static bool keel_map_i64_rehash(keel_map_i64_t* m, size_t new_cap) {
    const size_t word_bytes = new_cap * sizeof(int64_t);
    int64_t* nk = keel_rt_audit_calloc(word_bytes);
    int64_t* nv = nk ? keel_rt_audit_calloc(word_bytes) : NULL;
    uint8_t* ns = nv ? keel_rt_audit_calloc(new_cap) : NULL;
    if (!ns) {
        keel_rt_audit_free(nk, word_bytes);
        keel_rt_audit_free(nv, word_bytes);
        return false;
    }
    size_t mask = new_cap - 1;
    for (size_t i = 0; i < m->cap; ++i) {
        if (m->states[i] == 1) {
            size_t idx = (size_t)(keel_hash_i64(m->keys[i], m->seed) & mask);
            while (ns[idx] == 1) idx = (idx + 1) & mask;
            nk[idx] = m->keys[i];
            nv[idx] = m->vals[i];
            ns[idx] = 1;
        }
    }
    if (!m->cap) keel_rt_audit_change_handles(1);
    keel_rt_audit_free(m->keys, m->cap * sizeof(*m->keys));
    keel_rt_audit_free(m->vals, m->cap * sizeof(*m->vals));
    keel_rt_audit_free(m->states, m->cap * sizeof(*m->states));
    m->keys = nk; m->vals = nv; m->states = ns; m->cap = new_cap;
    return true;
}

/* An unsuccessful lookup returns the preferred insertion slot. Probing
 * must terminate even if churn has left every empty bucket a tombstone. */
static size_t map_i64_find(const keel_map_i64_t* m, int64_t key, bool* found) {
    *found = false;
    if (!m->cap) return SIZE_MAX;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    size_t tombstone = SIZE_MAX;
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (!m->states[idx]) return tombstone == SIZE_MAX ? idx : tombstone;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            *found = true;
            return idx;
        }
        if (m->states[idx] == 2 && tombstone == SIZE_MAX) tombstone = idx;
        idx = (idx + 1) & mask;
    }
    return tombstone;
}

bool keel_map_i64_put(keel_map_i64_t* m, int64_t key, int64_t val) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return false;
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (found) {
        m->vals[idx] = val;
        return true;
    }

    size_t threshold = m->cap / 10 * 7 + (m->cap % 10 * 7 + 9) / 10;
    if (!m->cap || m->len + 1 >= threshold) {
        if (m->cap > SIZE_MAX / sizeof(*m->keys) / 2) return false;
        size_t next = m->cap ? m->cap * 2 : 16;
        if (!keel_map_i64_rehash(m, next)) return false;
        idx = map_i64_find(m, key, &found);
    }
    m->keys[idx] = key;
    m->vals[idx] = val;
    m->states[idx] = 1;
    ++m->len;
    ++m->version;
    return true;
}

bool keel_map_i64_get(const keel_map_i64_t* m, int64_t key, int64_t* out) {
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (found && out) *out = m->vals[idx];
    return found;
}

bool keel_map_i64_remove(keel_map_i64_t* m, int64_t key) {
    if (!keel_collection_check_unpinned(m->iter_pin)) return false;
    bool found;
    size_t idx = map_i64_find(m, key, &found);
    if (!found) return false;
    m->states[idx] = 2;
    --m->len;
    ++m->version;
    return true;
}

void keel_map_i64_iter_begin(keel_map_i64_t* m) { keel_collection_begin_pin(&m->iter_pin); }
void keel_map_i64_iter_end(keel_map_i64_t* m) { keel_collection_end_pin(&m->iter_pin); }
void keel_map_i64_check_version(const keel_map_i64_t* m, uint32_t expected) {
    keel_collection_check_version(m->version, expected);
}

void keel_set_i64_init(keel_set_i64_t* s, uint64_t rng_seed) { keel_map_i64_init(&s->inner, rng_seed); }
void keel_set_i64_free(keel_set_i64_t* s) { keel_map_i64_free(&s->inner); }
bool keel_set_i64_insert(keel_set_i64_t* s, int64_t key) { return keel_map_i64_put(&s->inner, key, 1); }
bool keel_set_i64_contains(const keel_set_i64_t* s, int64_t key) { return keel_map_i64_get(&s->inner, key, NULL); }

void keel_fixed_vec_i64_init(keel_fixed_vec_i64_t* v, size_t cap) {
    v->len = 0;
    v->cap = cap <= KEEL_FIXED_VEC_MAX ? cap : KEEL_FIXED_VEC_MAX;
}

bool keel_fixed_vec_i64_try_push(keel_fixed_vec_i64_t* v, int64_t val) {
    if (v->len >= v->cap) return false;
    v->data[v->len++] = val;
    return true;
}

bool keel_fixed_vec_i64_pop(keel_fixed_vec_i64_t* v, int64_t* out) {
    if (v->len == 0) return false;
    int64_t val = v->data[--v->len];
    if (out) *out = val;
    return true;
}

/* Minimal byte/string/buffer primitives for pure-Keel std.json / std.net / std.sql */
const char* keel_str_concat(const char* a, const char* b) {
    const size_t la = a && *a ? strlen(a) : 0;
    const size_t lb = b && *b ? strlen(b) : 0;
    if (la > SIZE_MAX - lb) keel_trap("out of memory concatenating string");
    char* out = keel_rt_alloc_cstr(la + lb);
    if (!out) keel_trap("out of memory concatenating string");
    if (la > 0) memcpy(out, a, la);
    if (lb > 0) memcpy(out + la, b, lb);
    out[la + lb] = '\0';
    return out;
}

int64_t keel_str_byte_len(const char* s) {
    return s ? (int64_t)strlen(s) : 0;
}

int64_t keel_str_byte_at(const char* s, int64_t idx) {
    if (!s || idx < 0) return -1;
    size_t n = strlen(s);
    if ((size_t)idx >= n) return -1;
    return (int64_t)(uint8_t)s[idx];
}

int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx) {
    if (!s || len < 0 || idx < 0 || idx >= len) return -1;
    return (int64_t)(uint8_t)s[idx];
}

const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end) {
    if (!s || start < 0 || end < start) return "";
    size_t n = strlen(s);
    if ((size_t)start > n) start = (int64_t)n;
    if ((size_t)end > n) end = (int64_t)n;
    size_t len = (size_t)(end - start);
    char* out = keel_rt_alloc_cstr(len);
    if (!out) return "";
    if (len > 0) memcpy(out, s + start, len);
    out[len] = '\0';
    return out;
}

int64_t keel_str_eq_cstr(const char* a, const char* b) {
    if (!a || !b) return (a == b) ? 1 : 0;
    return strcmp(a, b) == 0 ? 1 : 0;
}

typedef struct {
    char* data;
    size_t len;
    size_t cap;
    void* arena;
} keel_c_strbuf_t;

int64_t keel_buf_new(void) {
    void* arena = keel_mem_has_scoped_arena() ? keel_mem_current() : NULL;
    keel_c_strbuf_t* b;
    if (arena) {
        const size_t cap = 512;
        b = keel_mem_scoped_alloc(arena, sizeof(*b) + cap, 16);
        if (!b) {
            keel_trap("out of memory creating scoped string buffer");
            return 0;
        }
        *b = (keel_c_strbuf_t){.data = (char*)(b + 1), .cap = cap, .arena = arena};
    } else {
        b = keel_rt_audit_calloc(sizeof(*b));
        if (!b) return 0;
        b->cap = 64;
        b->data = keel_rt_audit_malloc(b->cap);
        if (!b->data) {
            keel_rt_audit_free(b, sizeof(*b));
            return 0;
        }
        keel_rt_audit_change_handles(1);
    }
    b->data[0] = '\0';
    return (int64_t)(uintptr_t)b;
}

static bool keel_buf_ensure(keel_c_strbuf_t* b, size_t extra) {
    if (extra < b->cap - b->len) return true;
    if (extra >= SIZE_MAX - b->len) keel_trap("out of memory growing string buffer");
    size_t need = b->len + extra + 1;
    size_t cap = b->cap;
    while (cap < need) cap = cap > SIZE_MAX / 2 ? need : cap * 2;
    char* data;
    if (b->arena) {
        data = keel_mem_scoped_alloc(b->arena, cap, 16);
        if (!data) keel_trap("out of memory growing string buffer");
        memcpy(data, b->data, b->len + 1);
    } else {
        /* The void ABI traps on real OOM. An injected failure leaves the
         * buffer intact and is observable through the audit or the _r ABI. */
        if (!keel_rt_audit_allow_alloc()) return false;
        data = realloc(b->data, cap);
        if (!data) keel_trap("out of memory growing string buffer");
        keel_rt_audit_resize(b->cap, cap);
    }
    b->data = data;
    b->cap = cap;
    return true;
}

void keel_buf_push_byte(int64_t h, int64_t ch) {
    (void)keel_buf_push_byte_r(h, ch);
}

static int64_t keel_buf_append(keel_c_strbuf_t* b, const char* s, size_t n) {
    if (n >= b->cap - b->len) {
        uintptr_t offset = (uintptr_t)s - (uintptr_t)b->data;
        if (!keel_buf_ensure(b, n)) return -1;
        if (offset < b->len) s = b->data + offset;
    }
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
    return 0;
}

void keel_buf_push_str(int64_t h, const char* s) {
    (void)keel_buf_push_str_r(h, s);
}

void keel_buf_push_i64(int64_t h, int64_t v) {
    (void)keel_buf_push_i64_r(h, v);
}

const char* keel_buf_as_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return (b && b->data) ? b->data : "";
}

const char* keel_buf_take_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || !b->data) return "";
    if (!keel_mem_has_scoped_arena() && !keel_rt_audit_allow_alloc()) return "";
    char* out = keel_rt_alloc_cstr(b->len);
    if (!out) return "";
    memcpy(out, b->data, b->len);
    out[b->len] = '\0';
    return out;
}

void keel_buf_free(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || b->arena) return;
    keel_rt_audit_free(b->data, b->cap);
    keel_rt_audit_free(b, sizeof(*b));
    keel_rt_audit_change_handles(-1);
}

// ── Bootstrap-friendly handle-based Vec<i64> / Vec<str> & i64-returning buf ops ──

typedef struct {
    int64_t* data;
    size_t len;
    size_t cap;
} keel_c_ivec_t;

typedef struct {
    char** data;
    size_t len;
    size_t cap;
} keel_c_svec_t;

int64_t keel_ivec_new(void) {
    keel_c_ivec_t* v = keel_rt_audit_calloc(sizeof(*v));
    if (v) keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)v;
}

int64_t keel_ivec_push(int64_t h, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        if (v->cap > SIZE_MAX / sizeof(*v->data) / 2) return -1;
        size_t nc = v->cap ? v->cap * 2 : 64;
        int64_t* nd = keel_rt_audit_realloc(v->data, v->cap * sizeof(*nd), nc * sizeof(*nd));
        if (!nd) return -1;
        v->data = nd;
        v->cap = nc;
    }
    v->data[v->len] = val;
    return (int64_t)(v->len++);
}

int64_t keel_ivec_get(int64_t h, int64_t idx) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return 0;
    return v->data[idx];
}

int64_t keel_ivec_set(int64_t h, int64_t idx, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    v->data[idx] = val;
    return 0;
}

int64_t keel_ivec_len(int64_t h) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_svec_new(void) {
    keel_c_svec_t* v = keel_rt_audit_calloc(sizeof(*v));
    if (v) keel_rt_audit_change_handles(1);
    return (int64_t)(uintptr_t)v;
}

int64_t keel_svec_push(int64_t h, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->cap > SIZE_MAX / sizeof(*v->data) / 2 && v->len == v->cap) return -1;
    size_t n = s ? strlen(s) : 0;
    char* copy = keel_rt_audit_malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 64;
        char** nd = keel_rt_audit_realloc(v->data, v->cap * sizeof(*nd), nc * sizeof(*nd));
        if (!nd) {
            keel_rt_audit_free(copy, n + 1);
            return -1;
        }
        v->data = nd;
        v->cap = nc;
    }
    v->data[v->len] = copy;
    return (int64_t)(v->len++);
}

const char* keel_svec_get(int64_t h, int64_t idx) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return "";
    return v->data[idx];
}

int64_t keel_svec_set(int64_t h, int64_t idx, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    size_t n = s ? strlen(s) : 0;
    char* copy = keel_rt_audit_malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    keel_rt_audit_free(v->data[idx], strlen(v->data[idx]) + 1);
    v->data[idx] = copy;
    return 0;
}

int64_t keel_svec_len(int64_t h) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return 0;
    if (!keel_buf_ensure(b, 1)) return -1;
    b->data[b->len++] = (char)(ch & 0xFF);
    b->data[b->len] = '\0';
    return 0;
}

int64_t keel_buf_push_str_r(int64_t h, const char* s) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return b && s ? keel_buf_append(b, s, strlen(s)) : 0;
}

int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return 0;
    char digits[20];
    char* end = digits + sizeof(digits);
    char* start = end;
    uint64_t magnitude = v < 0 ? 0 - (uint64_t)v : (uint64_t)v;
    do {
        *--start = (char)('0' + magnitude % 10);
        magnitude /= 10;
    } while (magnitude);
    if (v < 0) *--start = '-';
    return keel_buf_append(b, start, (size_t)(end - start));
}

int64_t keel_buf_clear(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (!b) return -1;
    b->len = 0;
    if (b->data) b->data[0] = '\0';
    return 0;
}
