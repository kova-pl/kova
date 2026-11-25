#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_types.h"

#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <direct.h>
#include <windows.h>
#else
#include <sys/wait.h>
#include <unistd.h>
#endif

static keel_domain_t g_default_domain;
static _Atomic bool g_default_domain_booted;
static atomic_flag g_default_domain_gate = ATOMIC_FLAG_INIT;

static void keel_lock_default_domain(void) {
    while (atomic_flag_test_and_set_explicit(&g_default_domain_gate, memory_order_acquire)) {}
}

void keel_rt_domain_boot(void) {
    keel_lock_default_domain();
    if (!atomic_load_explicit(&g_default_domain_booted, memory_order_relaxed)) {
        keel_domain_boot(&g_default_domain, 1, 64LL * 1024LL * 1024LL, 0x9e3779b97f4a7c15ULL);
        atomic_store_explicit(&g_default_domain_booted, true, memory_order_release);
    }
    atomic_flag_clear_explicit(&g_default_domain_gate, memory_order_release);
}

void keel_rt_domain_shutdown(void) {
    keel_lock_default_domain();
    if (atomic_load_explicit(&g_default_domain_booted, memory_order_relaxed)) {
        keel_domain_shutdown(&g_default_domain);
        atomic_store_explicit(&g_default_domain_booted, false, memory_order_release);
    }
    atomic_flag_clear_explicit(&g_default_domain_gate, memory_order_release);
}

static void keel_trap_write(const char* text, size_t len) {
#if defined(_WIN32)
    DWORD written;
    WriteFile(GetStdHandle(STD_ERROR_HANDLE), text, (DWORD)len, &written, NULL);
#else
    while (len != 0) {
        ssize_t written = write(STDERR_FILENO, text, len);
        if (written <= 0) return;
        text += written;
        len -= (size_t)written;
    }
#endif
}

void keel_trap(const char* msg) {
    /* The legacy ABI has no frame argument, and resolving a frame can allocate
     * on a previously unseen OS thread. Capture the identity already available. */
    uint64_t domain_id = atomic_load_explicit(&g_default_domain_booted, memory_order_acquire) ? 1 : 0;
    if (keel_rt_record_fatal_packet("RuntimeTrap", msg ? msg : "unknown trap", domain_id, 0)) {
        static const char prefix[] = "keel runtime trap: ";
        const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet();
        keel_trap_write(prefix, sizeof(prefix) - 1);
        keel_trap_write(packet->message, strlen(packet->message));
        keel_trap_write("\n", 1);
    }
    _Exit(101);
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
#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

#define KEEL_MEM_MAX_DEPTH 128
static KEEL_THREAD_LOCAL keel_chunk_mgr_t* g_mem_stack[KEEL_MEM_MAX_DEPTH];
static KEEL_THREAD_LOCAL size_t g_mem_depth = 0;
static KEEL_THREAD_LOCAL keel_chunk_mgr_t* g_root_arena = NULL;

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
static KEEL_THREAD_LOCAL keel_ctx_entry_t g_ctx_stack[KEEL_CTX_MAX_DEPTH];
static KEEL_THREAD_LOCAL size_t g_ctx_depth = 0;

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

/* Stage-1 CLI helpers. Successful path results are owned by the caller. */
int64_t keel_run_cmd(const char* cmd) {
    if (!cmd) return -1;
    const int rc = system(cmd);
#if defined(_WIN32)
    return rc;
#else
    if (rc == -1) return -1;
    if (WIFEXITED(rc)) return WEXITSTATUS(rc);
    if (WIFSIGNALED(rc)) return 128 + WTERMSIG(rc);
    return -1;
#endif
}

int64_t keel_remove_file(const char* path) {
    return path && remove(path) == 0 ? 0 : -1;
}

int64_t keel_remove_dir(const char* path) {
    if (!path) return -1;
#if defined(_WIN32)
    return _rmdir(path);
#else
    return rmdir(path);
#endif
}

static bool keel_path_is_separator(char c) {
    return c == '/' || c == '\\';
}

static size_t keel_path_root_length(const char* path, size_t length) {
    if (length == 0) return 0;
    if (keel_path_is_separator(path[0])) return 1;
    const bool drive = (path[0] >= 'A' && path[0] <= 'Z') || (path[0] >= 'a' && path[0] <= 'z');
    return length >= 3 && drive && path[1] == ':' && keel_path_is_separator(path[2]) ? 3 : 0;
}

static char* keel_path_copy(const char* path, size_t length) {
    char* copy = (char*)malloc(length + 1);
    if (!copy) return NULL;
    memcpy(copy, path, length);
    copy[length] = '\0';
    return copy;
}

const char* keel_path_dirname(const char* path) {
    if (!path) return keel_path_copy(".", 1);
    size_t end = strlen(path);
    const size_t root = keel_path_root_length(path, end);
    while (end > root && keel_path_is_separator(path[end - 1])) --end;
    while (end > root && !keel_path_is_separator(path[end - 1])) --end;
    while (end > root && keel_path_is_separator(path[end - 1])) --end;
    return end == 0 ? keel_path_copy(".", 1) : keel_path_copy(path, end);
}

const char* keel_path_join(const char* a, const char* b) {
    if (!a) a = "";
    if (!b) b = "";
    size_t left = strlen(a);
    const size_t right = strlen(b);
    if (left == 0 || keel_path_root_length(b, right) != 0) return keel_path_copy(b, right);
    if (right == 0) return keel_path_copy(a, left);
    while (left > 0 && keel_path_is_separator(a[left - 1])) --left;
    if (left > SIZE_MAX - right || left + right > SIZE_MAX - 2) return NULL;

    char* path = (char*)malloc(left + right + 2);
    if (!path) return NULL;
    memcpy(path, a, left);
    path[left] = '/';
    memcpy(path + left + 1, b, right + 1);
    return path;
}

const char* keel_path_realpath(const char* path) {
    if (!path || !*path) return "";
#if defined(_WIN32)
    char resolved[_MAX_PATH];
    if (!_fullpath(resolved, path, _MAX_PATH)) return "";
    char* result = keel_path_copy(resolved, strlen(resolved));
#else
    char* result = realpath(path, NULL);
#endif
    return result ? result : "";
}

const char* keel_make_temp_dir(const char* prefix) {
    if (!prefix) prefix = "";
    if (strpbrk(prefix, "/\\")) return "";
#if defined(_WIN32)
    char root[MAX_PATH + 1];
    DWORD len = GetTempPathA((DWORD)sizeof(root), root);
    if (!len || len >= sizeof(root)) return "";

    static volatile LONG counter = 0;
    const unsigned long pid = GetCurrentProcessId();
    char path[MAX_PATH + 1];
    for (;;) {
        const unsigned long id = (unsigned long)InterlockedIncrement(&counter);
        const int n = snprintf(path, sizeof(path), "%s%s%lu-%lu", root, prefix, pid, id);
        if (n < 0 || (size_t)n >= sizeof(path)) return "";
        if (CreateDirectoryA(path, NULL)) {
            char* result = keel_path_copy(path, (size_t)n);
            if (result) return result;
            keel_remove_dir(path);
            return "";
        }
        if (GetLastError() != ERROR_ALREADY_EXISTS) return "";
    }
#else
    const char* root = getenv("TMPDIR");
    if (!root || !*root) root = "/tmp";
    const size_t root_len = strlen(root);
    const char* sep = root[root_len - 1] == '/' ? "" : "/";
    const size_t prefix_len = strlen(prefix);
    const size_t suffix_space = sizeof("/XXXXXX");
    if (root_len > SIZE_MAX - suffix_space || prefix_len > SIZE_MAX - suffix_space - root_len) return "";
    const size_t path_size = root_len + prefix_len + suffix_space;
    char* path = (char*)malloc(path_size);
    if (!path) return "";
    snprintf(path, path_size, "%s%s%sXXXXXX", root, sep, prefix);
    if (mkdtemp(path)) return path;
    free(path);
    return "";
#endif
}

const char* keel_env_get(const char* name) {
    const char* value = name ? getenv(name) : NULL;
    return value ? value : "";
}
