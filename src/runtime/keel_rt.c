#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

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
    if (!out) exit(1);
    if (la > 0) memcpy(out, a, la);
    if (lb > 0) memcpy(out + la, b, lb);
    out[la + lb] = '\0';
    return out;
}

/* Thread-local scoped @context_value stack for `with (...)` & `context.get[T]()` */
typedef struct {
    uint64_t type_id;
    const void* ptr;
} keel_ctx_entry_t;

#define KEEL_CTX_MAX_DEPTH 256
static _Thread_local keel_ctx_entry_t g_ctx_stack[KEEL_CTX_MAX_DEPTH];
static _Thread_local size_t g_ctx_depth = 0;

void keel_ctx_push(uint64_t type_id, const void* ptr) {
    if (g_ctx_depth >= KEEL_CTX_MAX_DEPTH) {
        fprintf(stderr, "keel runtime trap: context stack overflow\n");
        exit(1);
    }
    g_ctx_stack[g_ctx_depth].type_id = type_id;
    g_ctx_stack[g_ctx_depth].ptr = ptr;
    ++g_ctx_depth;
}

void keel_ctx_pop(uint64_t type_id) {
    if (g_ctx_depth == 0) return;
    /* Pop matching top entry */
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
