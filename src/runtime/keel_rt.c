#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static keel_domain_t g_default_domain;
static bool g_default_domain_booted = false;

void keel_rt_domain_boot(void) {
    if (!g_default_domain_booted) {
        keel_domain_boot(&g_default_domain, 1, 64LL * 1024LL * 1024LL, 0x9e3779b97f4a7c15ULL);
        g_default_domain_booted = true;
    }
}

void keel_rt_domain_shutdown(void) {
    if (g_default_domain_booted) {
        keel_domain_shutdown(&g_default_domain);
        g_default_domain_booted = false;
    }
}

void keel_trap(const char* msg) {
    keel_trap_action_t act = keel_rt_evaluate_trap("RuntimeTrap", msg ? msg : "unknown trap");
    fprintf(stderr, "keel runtime trap (%s): %s\n",
            act == KEEL_TRAP_POISON_AND_ABORT ? "PoisonAndAbort" : "IsolateTask",
            msg ? msg : "unknown trap");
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

/* ============================================================
 * MemManager 64KB Chunk/Slab Bridge (`new T` & `with (mem: ...)`)
 * ============================================================ */
#define KEEL_MEM_MAX_DEPTH 128
static _Thread_local keel_chunk_mgr_t* g_mem_stack[KEEL_MEM_MAX_DEPTH];
static _Thread_local size_t g_mem_depth = 0;
static _Thread_local keel_chunk_mgr_t* g_root_arena = NULL;

void* keel_arena_create(int64_t capacity) {
    if (capacity <= 0) capacity = (int64_t)KEEL_CHUNK_SIZE;
    keel_chunk_mgr_t* m = keel_chunk_mgr_create(capacity);
    if (!m) keel_trap("out of memory creating 64KB chunk MemManager");
    return m;
}

void keel_arena_destroy(void* mgr) {
    if (!mgr) return;
    keel_chunk_mgr_destroy((keel_chunk_mgr_t*)mgr);
}

int64_t keel_arena_used(void* mgr) {
    keel_chunk_mgr_t* m = (keel_chunk_mgr_t*)mgr;
    if (!m || !m->chunk || m->chunk->destroyed) return 0;
    return m->chunk->used_bytes;
}

int64_t keel_arena_live(void* mgr) {
    keel_chunk_mgr_t* m = (keel_chunk_mgr_t*)mgr;
    if (!m || !m->chunk || m->chunk->destroyed) return 0;
    return m->chunk->live_objects;
}

void* keel_mem_current(void) {
    if (g_mem_depth > 0) return g_mem_stack[g_mem_depth - 1];
    if (!g_root_arena) {
        g_root_arena = keel_chunk_mgr_create((int64_t)KEEL_CHUNK_SIZE);
    }
    return g_root_arena;
}

void keel_mem_push(void* mgr) {
    if (g_mem_depth >= KEEL_MEM_MAX_DEPTH) keel_trap("context.mem stack overflow");
    g_mem_stack[g_mem_depth++] = (keel_chunk_mgr_t*)mgr;
}

void keel_mem_pop(void) {
    if (g_mem_depth > 0) --g_mem_depth;
}

void* keel_arena_alloc(void* mgr, int64_t size) {
    keel_chunk_mgr_t* m = mgr ? (keel_chunk_mgr_t*)mgr : (keel_chunk_mgr_t*)keel_mem_current();
    if (!m || !m->chunk || m->chunk->destroyed) keel_trap("allocation from destroyed MemManager");
    if (size <= 0) size = 8;
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(m, (size_t)size);
    if (!ref.ptr) keel_trap("MemManager budget exceeded");
    return ref.ptr;
}

const char* keel_str_concat(const char* a, const char* b) {
    const size_t la = a ? strlen(a) : 0;
    const size_t lb = b ? strlen(b) : 0;
    char* out = (g_mem_depth > 0)
                    ? (char*)keel_arena_alloc(NULL, (int64_t)(la + lb + 1))
                    : (char*)malloc(la + lb + 1);
    if (la > 0) memcpy(out, a, la);
    if (lb > 0) memcpy(out + la, b, lb);
    out[la + lb] = '\0';
    return out;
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

/* ============================================================
 * Phase A3: CLI args, stderr, exit, and minimal OS File I/O
 * ============================================================ */
static int g_keel_argc = 0;
static char** g_keel_argv = NULL;

void keel_rt_set_args(int argc, char** argv) {
    g_keel_argc = argc;
    g_keel_argv = argv;
}

int64_t keel_argc(void) { return (int64_t)g_keel_argc; }

const char* keel_argv(int64_t idx) {
    if (idx < 0 || idx >= (int64_t)g_keel_argc || !g_keel_argv) return "";
    return g_keel_argv[idx] ? g_keel_argv[idx] : "";
}

void keel_eprintln(const char* s) {
    fprintf(stderr, "%s\n", s ? s : "");
}

void keel_exit(int64_t code) {
    keel_rt_domain_shutdown();
    exit((int)code);
}

int64_t keel_file_exists(const char* path) {
    if (!path) return 0;
    FILE* f = fopen(path, "rb");
    if (!f) return 0;
    fclose(f);
    return 1;
}

const char* keel_read_file(const char* path) {
    if (!path) return "";
    FILE* f = fopen(path, "rb");
    if (!f) return "";
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (sz < 0) { fclose(f); return ""; }
    char* buf = (char*)malloc((size_t)sz + 1);
    if (!buf) { fclose(f); return ""; }
    size_t n = fread(buf, 1, (size_t)sz, f);
    buf[n] = '\0';
    fclose(f);
    return buf;
}

int64_t keel_write_file(const char* path, const char* content) {
    if (!path || !content) return -1;
    FILE* f = fopen(path, "wb");
    if (!f) return -1;
    size_t len = strlen(content);
    size_t w = fwrite(content, 1, len, f);
    fclose(f);
    return w == len ? 0 : -1;
}
