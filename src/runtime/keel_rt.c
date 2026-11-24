#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

void keel_trap(const char* msg) {
    fprintf(stderr, "keel runtime trap: %s\n", msg ? msg : "unknown trap");
    exit(101);
}

void keel_println(const char* s) {
    puts(s ? s : "");
}

void keel_print_str(const char* s) {
    fputs(s ? s : "", stdout);
}

void keel_print_i64(int64_t v) {
    printf("%lld\n", (long long)v);
}

void keel_print_f64(double v) {
    printf("%g\n", v);
}

void keel_print_bool(bool b) {
    puts(b ? "true" : "false");
}

void keel_assert_eq(int64_t a, int64_t b) {
    if (a != b) {
        fprintf(stderr, "assertion failed: %lld != %lld\n", (long long)a, (long long)b);
        exit(1);
    }
}

const char* keel_str_concat(const char* a, const char* b) {
    const size_t la = a ? strlen(a) : 0;
    const size_t lb = b ? strlen(b) : 0;
    char* out = (char*)malloc(la + lb + 1);
    if (!out) keel_trap("out of memory in str_concat");
    if (la > 0) memcpy(out, a, la);
    if (lb > 0) memcpy(out + la, b, lb);
    out[la + lb] = '\0';
    return out;
}

/* ============================================================
 * MemManager Arena Runtime (`new T { ... }` & `with (mem: ...)`)
 * ============================================================ */
typedef struct {
    uint8_t* buffer;
    int64_t capacity;
    int64_t used;
    int64_t live_objects;
    uint64_t generation;
    bool destroyed;
} keel_arena_t;

#define KEEL_MEM_MAX_DEPTH 128
static _Thread_local keel_arena_t* g_mem_stack[KEEL_MEM_MAX_DEPTH];
static _Thread_local size_t g_mem_depth = 0;
static _Thread_local keel_arena_t* g_root_arena = NULL;

void* keel_arena_create(int64_t capacity) {
    if (capacity <= 0) capacity = 64 * 1024;
    keel_arena_t* a = (keel_arena_t*)calloc(1, sizeof(keel_arena_t));
    if (!a) keel_trap("out of memory creating arena");
    a->buffer = (uint8_t*)calloc(1, (size_t)capacity);
    if (!a->buffer) keel_trap("out of memory allocating arena chunk");
    a->capacity = capacity;
    a->used = 0;
    a->live_objects = 0;
    a->generation = 1;
    a->destroyed = false;
    return a;
}

void keel_arena_destroy(void* mgr) {
    keel_arena_t* a = (keel_arena_t*)mgr;
    if (!a || a->destroyed) return;
    a->destroyed = true;
    a->generation += 1;
    a->used = 0;
    a->live_objects = 0;
    free(a->buffer);
    a->buffer = NULL;
}

int64_t keel_arena_used(void* mgr) {
    keel_arena_t* a = (keel_arena_t*)mgr;
    return a ? a->used : 0;
}

int64_t keel_arena_live(void* mgr) {
    keel_arena_t* a = (keel_arena_t*)mgr;
    return a ? a->live_objects : 0;
}

void* keel_mem_current(void) {
    if (g_mem_depth > 0) return g_mem_stack[g_mem_depth - 1];
    if (!g_root_arena) {
        g_root_arena = (keel_arena_t*)keel_arena_create(1024 * 1024);
    }
    return g_root_arena;
}

void keel_mem_push(void* mgr) {
    if (g_mem_depth >= KEEL_MEM_MAX_DEPTH) keel_trap("context.mem stack overflow");
    g_mem_stack[g_mem_depth++] = (keel_arena_t*)mgr;
}

void keel_mem_pop(void) {
    if (g_mem_depth > 0) --g_mem_depth;
}

void* keel_arena_alloc(void* mgr, int64_t size) {
    keel_arena_t* a = mgr ? (keel_arena_t*)mgr : (keel_arena_t*)keel_mem_current();
    if (!a || a->destroyed) keel_trap("allocation from destroyed MemManager");
    int64_t aligned = (size + 7) & ~7LL;
    if (aligned <= 0) aligned = 8;
    if (a->used + aligned > a->capacity) {
        keel_trap("MemManager budget exceeded");
    }
    void* ptr = a->buffer + a->used;
    a->used += aligned;
    a->live_objects += 1;
    return ptr;
}

/* ============================================================
 * Scoped @context_value Stack (`with (...)` & `context.get[T]()`)
 * ============================================================ */
typedef struct {
    uint64_t type_id;
    const void* ptr;
} keel_ctx_entry_t;

#define KEEL_CTX_MAX_DEPTH 256
static _Thread_local keel_ctx_entry_t g_ctx_stack[KEEL_CTX_MAX_DEPTH];
static _Thread_local size_t g_ctx_depth = 0;

void keel_ctx_push(uint64_t type_id, const void* ptr) {
    if (g_ctx_depth >= KEEL_CTX_MAX_DEPTH) keel_trap("context stack overflow");
    g_ctx_stack[g_ctx_depth].type_id = type_id;
    g_ctx_stack[g_ctx_depth].ptr = ptr;
    ++g_ctx_depth;
}

void keel_ctx_pop(uint64_t type_id) {
    if (g_ctx_depth == 0) return;
    if (g_ctx_stack[g_ctx_depth - 1].type_id == type_id) {
        --g_ctx_depth;
    }
}

const void* keel_ctx_get(uint64_t type_id) {
    for (size_t i = g_ctx_depth; i > 0; --i) {
        if (g_ctx_stack[i - 1].type_id == type_id) {
            return g_ctx_stack[i - 1].ptr;
        }
    }
    return NULL;
}
