// verify_cmd: cc -std=c11 -Wall -Wextra -O2 -pthread -Iruntime/abi/include -Iruntime/native runtime/native/rt_core_pal.c runtime/native/rt_host_daemon_pal.c tests/rt_c99/test_rt_lazy_tls.c -o /tmp/f1a_test_rt_lazy_tls && /tmp/f1a_test_rt_lazy_tls && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#elif defined(__linux__) && !defined(_DEFAULT_SOURCE)
#define _DEFAULT_SOURCE
#endif

#include "kova/runtime/rt_alloc.h"
#include "kova/runtime/rt_coro.h"
#include "kova/runtime/rt_debug.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_test.h"

#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#ifndef PSAPI_VERSION
#define PSAPI_VERSION 2
#endif
#include <process.h>
#include <windows.h>
#include <psapi.h>
#else
#include <pthread.h>
#include <spawn.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
extern char** environ;
#endif

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

#define CHECK(expr)                                                                  \
    do {                                                                             \
        if (!(expr)) {                                                               \
            fprintf(stderr, "%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #expr); \
            fflush(stderr);                                                          \
            abort();                                                                 \
        }                                                                            \
    } while (0)

void* kova_core_track_storage(void);
void kova_core_track_thread_teardown(void);
size_t kova_core_track_live_storage_count(void);
int kd_add(int fd);
int kd_poll(int timeout);
int kd_ready(int slot);
size_t kd_interests_live_storage_count(void);
#if !defined(_WIN32)
void kd_interests_teardown(void);
#endif

keel_os_thread_id_t keel_os_thread_id(void) {
#if defined(_WIN32)
    return GetCurrentThreadId();
#else
    return pthread_self();
#endif
}

size_t keel_debug_snapshot_images(keel_debug_image_record_t* out, size_t capacity) {
    (void)out;
    (void)capacity;
    return 0;
}

#if !defined(_WIN32)
size_t keel_debug_capture_pcs(uint64_t* pcs, size_t capacity) {
    (void)pcs;
    (void)capacity;
    return 0;
}
#endif

keel_task_stats_t keel_ws_sched_stats(keel_ws_sched_t* scheduler) {
    (void)scheduler;
    keel_task_stats_t stats = {0};
    return stats;
}

keel_allocator_t keel_system_allocator(void) {
    keel_allocator_t allocator = {0};
    return allocator;
}

void* kova_core_test_alloc(void* ctx, keel_layout_t layout, keel_alloc_err_t* error) {
    (void)ctx;
    (void)layout;
    (void)error;
    return NULL;
}

bool kova_core_test_resize(void* ctx, void* ptr, size_t old_size, size_t align,
                           size_t new_size) {
    (void)ctx;
    (void)ptr;
    (void)old_size;
    (void)align;
    (void)new_size;
    return false;
}

void* kova_core_test_realloc(void* ctx, void* ptr, size_t old_size, size_t align,
                             size_t new_size, keel_alloc_err_t* error) {
    (void)ctx;
    (void)ptr;
    (void)old_size;
    (void)align;
    (void)new_size;
    (void)error;
    return NULL;
}

void kova_core_test_free(void* ctx, void* ptr, size_t size, size_t align) {
    (void)ctx;
    (void)ptr;
    (void)size;
    (void)align;
}

#if defined(__has_feature)
#if __has_feature(address_sanitizer)
#define KOVA_TEST_ASAN 1
#endif
#if __has_feature(leak_sanitizer) || (__has_feature(address_sanitizer) && defined(__linux__))
#define KOVA_TEST_LSAN 1
#endif
#endif
#if defined(__SANITIZE_ADDRESS__)
#ifndef KOVA_TEST_ASAN
#define KOVA_TEST_ASAN 1
#endif
#if defined(__linux__)
#ifndef KOVA_TEST_LSAN
#define KOVA_TEST_LSAN 1
#endif
#endif
#endif

#if defined(KOVA_TEST_LSAN)
extern int __lsan_do_recoverable_leak_check(void);
#endif

enum {
    TLS_LIMIT_BYTES = 64,
    KOVA_TRACK_STORAGE_HEADER = 40,
    KOVA_TRACK_SLOT_BYTES = 88,
    KOVA_TRACK_STORAGE_BYTES = KOVA_TRACK_STORAGE_HEADER + KEEL_ALLOC_TRACK_CAP * KOVA_TRACK_SLOT_BYTES,
    CHURN_THREADS = 10000,
#if defined(KOVA_TEST_ASAN)
    CHURN_RSS_LIMIT_BYTES = 1536 * 1024 * 1024,
#else
    CHURN_RSS_LIMIT_BYTES = 256 * 1024 * 1024,
#endif
};

_Static_assert(KOVA_TRACK_STORAGE_BYTES == 360488, "tracker storage ABI changed");

static uint16_t load_u16(const uint8_t* bytes, bool big_endian) {
    if (big_endian) {
        return (uint16_t)(((uint16_t)bytes[0] << 8) | bytes[1]);
    }
    return (uint16_t)(((uint16_t)bytes[1] << 8) | bytes[0]);
}

static uint32_t load_u32(const uint8_t* bytes, bool big_endian) {
    uint32_t value = 0;
    for (size_t i = 0; i < 4; ++i) {
        value |= (uint32_t)bytes[big_endian ? 3 - i : i] << (8 * i);
    }
    return value;
}

static uint64_t load_u64(const uint8_t* bytes, bool big_endian) {
    uint64_t value = 0;
    for (size_t i = 0; i < 8; ++i) {
        value |= (uint64_t)bytes[big_endian ? 7 - i : i] << (8 * i);
    }
    return value;
}

static bool named_section(const uint8_t* name, size_t available, const char* expected) {
    size_t length = strlen(expected);
    if (available <= length || memcmp(name, expected, length) != 0) return false;
    return name[length] == '\0' || name[length] == '.';
}

static bool fixed_name(const uint8_t* field, const char* expected) {
    size_t length = strlen(expected);
    return length < 16 && memcmp(field, expected, length) == 0 && field[length] == '\0';
}

static size_t elf_tls_bytes(const uint8_t* data, size_t size) {
    CHECK(size >= 52);
    CHECK(data[4] == 1 || data[4] == 2);
    CHECK(data[5] == 1 || data[5] == 2);
    bool is64 = data[4] == 2;
    bool big_endian = data[5] == 2;
    size_t shoff = is64 ? (size_t)load_u64(data + 40, big_endian)
                        : (size_t)load_u32(data + 32, big_endian);
    uint16_t shentsize = load_u16(data + (is64 ? 58 : 46), big_endian);
    uint16_t shnum = load_u16(data + (is64 ? 60 : 48), big_endian);
    uint16_t shstrndx = load_u16(data + (is64 ? 62 : 50), big_endian);
    CHECK(shentsize >= (is64 ? 64u : 40u));
    CHECK(shnum > 0 && shstrndx < shnum);
    CHECK(shoff <= size && (size_t)shnum * shentsize <= size - shoff);

    size_t shstr_header = shoff + (size_t)shstrndx * shentsize;
    size_t strings_offset =
        is64 ? (size_t)load_u64(data + shstr_header + 24, big_endian)
             : (size_t)load_u32(data + shstr_header + 16, big_endian);
    size_t strings_size =
        is64 ? (size_t)load_u64(data + shstr_header + 32, big_endian)
             : (size_t)load_u32(data + shstr_header + 20, big_endian);
    CHECK(strings_offset <= size && strings_size <= size - strings_offset);

    const uint8_t* strings = data + strings_offset;
    size_t total = 0;
    for (uint16_t i = 0; i < shnum; ++i) {
        size_t header = shoff + (size_t)i * shentsize;
        uint32_t name_offset = load_u32(data + header, big_endian);
        size_t section_size =
            is64 ? (size_t)load_u64(data + header + 32, big_endian)
                 : (size_t)load_u32(data + header + 20, big_endian);
        if (name_offset >= strings_size) continue;
        const uint8_t* name = strings + name_offset;
        size_t available = strings_size - name_offset;
        if (named_section(name, available, ".tbss") ||
            named_section(name, available, ".tdata")) {
            total += section_size;
        }
    }
    return total;
}

static size_t macho_tls_bytes(const uint8_t* data, size_t size, bool big_endian, bool is64) {
    size_t header_size = is64 ? 32u : 28u;
    CHECK(size >= header_size);
    uint32_t command_count = load_u32(data + 16, big_endian);
    size_t command_offset = header_size;
    size_t total = 0;
    for (uint32_t i = 0; i < command_count; ++i) {
        CHECK(command_offset <= size && size - command_offset >= 8);
        uint32_t command = load_u32(data + command_offset, big_endian);
        uint32_t command_size = load_u32(data + command_offset + 4, big_endian);
        CHECK(command_size >= 8 && command_size <= size - command_offset);
        if (is64 && command == 0x19u) {
            CHECK(command_size >= 72);
            uint32_t section_count = load_u32(data + command_offset + 64, big_endian);
            size_t section_offset = command_offset + 72;
            CHECK(section_offset <= size && (size_t)section_count <= (size - section_offset) / 80);
            for (uint32_t j = 0; j < section_count; ++j) {
                const uint8_t* section = data + section_offset + (size_t)j * 80;
                uint64_t section_size = load_u64(section + 40, big_endian);
                if (fixed_name(section, "__thread_bss") ||
                    fixed_name(section, "__thread_data")) {
                    total += (size_t)section_size;
                }
            }
        } else if (!is64 && command == 0x1u) {
            CHECK(command_size >= 56);
            uint32_t section_count = load_u32(data + command_offset + 48, big_endian);
            size_t section_offset = command_offset + 56;
            CHECK(section_offset <= size && (size_t)section_count <= (size - section_offset) / 68);
            for (uint32_t j = 0; j < section_count; ++j) {
                const uint8_t* section = data + section_offset + (size_t)j * 68;
                uint32_t section_size = load_u32(section + 36, big_endian);
                if (fixed_name(section, "__thread_bss") ||
                    fixed_name(section, "__thread_data")) {
                    total += section_size;
                }
            }
        }
        command_offset += command_size;
    }
    return total;
}

static size_t coff_tls_bytes(const uint8_t* data, size_t size) {
    CHECK(size >= 20);
    uint16_t section_count = load_u16(data + 2, false);
    uint16_t optional_size = load_u16(data + 16, false);
    size_t section_offset = 20u + optional_size;
    CHECK(section_offset <= size && (size_t)section_count <= (size - section_offset) / 40);
    size_t total = 0;
    for (uint16_t i = 0; i < section_count; ++i) {
        const uint8_t* header = data + section_offset + (size_t)i * 40;
        char name[9] = {0};
        memcpy(name, header, 8);
        uint32_t section_size = load_u32(header + 16, false);
        if (strncmp(name, ".tls$", 5) == 0 || strcmp(name, ".tls") == 0 ||
            strncmp(name, ".tdata", 6) == 0 || strncmp(name, ".tbss", 5) == 0) {
            total += section_size;
        }
    }
    return total;
}

static uint8_t* read_binary(const char* path, size_t* size_out) {
    FILE* file = fopen(path, "rb");
    CHECK(file != NULL);
    CHECK(fseek(file, 0, SEEK_END) == 0);
    long length = ftell(file);
    CHECK(length > 0);
    CHECK(fseek(file, 0, SEEK_SET) == 0);
    size_t size = (size_t)length;
    uint8_t* data = malloc(size);
    CHECK(data != NULL);
    CHECK(fread(data, 1, size, file) == size);
    CHECK(fclose(file) == 0);
    *size_out = size;
    return data;
}

static size_t object_tls_bytes(const char* path) {
    size_t size = 0;
    uint8_t* data = read_binary(path, &size);
    CHECK(size >= 4);
    static const uint8_t elf_magic[4] = {0x7f, 'E', 'L', 'F'};
    uint32_t little_magic = load_u32(data, false);
    uint32_t big_magic = load_u32(data, true);
    size_t total = 0;
    if (memcmp(data, elf_magic, sizeof elf_magic) == 0) {
        total = elf_tls_bytes(data, size);
    } else if (little_magic == 0xfeedfacfu || little_magic == 0xfeedfaceu) {
        total = macho_tls_bytes(data, size, false, little_magic == 0xfeedfacfu);
    } else if (big_magic == 0xfeedfacfu || big_magic == 0xfeedfaceu) {
        total = macho_tls_bytes(data, size, true, big_magic == 0xfeedfacfu);
    } else {
        total = coff_tls_bytes(data, size);
    }
    free(data);
    return total;
}

static void join_path(char out[PATH_MAX], const char* left, const char* right) {
    int written = snprintf(out, PATH_MAX, "%s/%s", left, right);
    CHECK(written > 0 && written < PATH_MAX);
}

static void find_repo_root(char out[PATH_MAX]) {
    const char* from_env = getenv("KOVA_REPO_ROOT");
    if (from_env != NULL && from_env[0] != '\0') {
        CHECK(strlen(from_env) < PATH_MAX);
        strcpy(out, from_env);
        return;
    }
    char resolved[PATH_MAX];
#if defined(_WIN32)
    bool resolved_path = _fullpath(resolved, __FILE__, PATH_MAX) != NULL;
#else
    bool resolved_path = realpath(__FILE__, resolved) != NULL;
#endif
    if (resolved_path) {
        for (int depth = 0; depth < 3; ++depth) {
            char* slash = strrchr(resolved, '/');
#if defined(_WIN32)
            char* backslash = strrchr(resolved, '\\');
            if (backslash != NULL && (slash == NULL || backslash > slash)) slash = backslash;
#endif
            if (slash == NULL || slash == resolved) break;
            *slash = '\0';
        }
        char probe[PATH_MAX];
        join_path(probe, resolved, "runtime/native/rt_core_pal.c");
        FILE* file = fopen(probe, "rb");
        if (file != NULL) {
            CHECK(fclose(file) == 0);
            strcpy(out, resolved);
            return;
        }
    }
#if defined(_WIN32)
    CHECK(GetCurrentDirectoryA(PATH_MAX, resolved) > 0);
#else
    CHECK(getcwd(resolved, sizeof resolved) != NULL);
#endif
    for (;;) {
        char probe[PATH_MAX];
        join_path(probe, resolved, "runtime/native/rt_core_pal.c");
        FILE* file = fopen(probe, "rb");
        if (file != NULL) {
            CHECK(fclose(file) == 0);
            strcpy(out, resolved);
            return;
        }
        char* slash = strrchr(resolved, '/');
#if defined(_WIN32)
        char* backslash = strrchr(resolved, '\\');
        if (backslash != NULL && (slash == NULL || backslash > slash)) slash = backslash;
#endif
        if (slash == NULL || slash == resolved) break;
        *slash = '\0';
    }
    CHECK(!"KOVA_REPO_ROOT or repository checkout required");
}

static void make_temp_dir(char out[PATH_MAX]) {
#if defined(_WIN32)
    char base[MAX_PATH];
    DWORD length = GetTempPathA((DWORD)sizeof base, base);
    CHECK(length > 0 && length < sizeof base);
    int written = snprintf(out, PATH_MAX, "%s/kova-rt-lazy-tls-%lu", base,
                           (unsigned long)GetCurrentProcessId());
    CHECK(written > 0 && written < PATH_MAX);
    CHECK(CreateDirectoryA(out, NULL) != 0);
#else
    const char* base = getenv("TMPDIR");
    if (base == NULL || base[0] == '\0') base = "/tmp";
    int written = snprintf(out, PATH_MAX, "%s/kova-rt-lazy-tls-XXXXXX", base);
    CHECK(written > 0 && written < PATH_MAX);
    CHECK(mkdtemp(out) != NULL);
#endif
}

static int run_tool(char* const argv[]) {
#if defined(_WIN32)
    return (int)_spawnvp(_P_WAIT, argv[0], (const char* const*)argv);
#else
    pid_t pid = 0;
    int spawn_rc = posix_spawnp(&pid, argv[0], NULL, NULL, argv, environ);
    if (spawn_rc != 0) return -1;
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return -1;
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
#endif
}

static void compile_object(const char* root, const char* source, const char* object) {
    char include_abi[PATH_MAX];
    char include_native[PATH_MAX];
    join_path(include_abi, root, "runtime/abi/include");
    join_path(include_native, root, "runtime/native");
    const char* compiler = getenv("CC");
    if (compiler == NULL || compiler[0] == '\0' || strchr(compiler, ' ') != NULL) {
        compiler = "cc";
    }
    char* argv[] = {
        (char*)compiler, "-std=c11", "-Wall", "-Wextra", "-I", include_abi, "-I",
        include_native, "-c", (char*)source, "-o", (char*)object, NULL,
    };
    CHECK(run_tool(argv) == 0);
}

static void test_object_tls_sections(void) {
    const char* core_object = getenv("KOVA_CORE_PAL_OBJ");
    const char* daemon_object = getenv("KOVA_HOST_DAEMON_PAL_OBJ");
    CHECK((core_object == NULL) == (daemon_object == NULL));
    if (core_object != NULL) {
        size_t core = object_tls_bytes(core_object);
        size_t daemon = object_tls_bytes(daemon_object);
        printf("static TLS bytes: rt_core_pal.o=%zu rt_host_daemon_pal.o=%zu\n", core, daemon);
        CHECK(core <= TLS_LIMIT_BYTES);
        CHECK(daemon <= TLS_LIMIT_BYTES);
        return;
    }

    char root[PATH_MAX];
    char core_source[PATH_MAX];
    char daemon_source[PATH_MAX];
    char temp_dir[PATH_MAX];
    char core_path[PATH_MAX];
    char daemon_path[PATH_MAX];
    find_repo_root(root);
    join_path(core_source, root, "runtime/native/rt_core_pal.c");
    join_path(daemon_source, root, "runtime/native/rt_host_daemon_pal.c");
    FILE* source_check = fopen(core_source, "rb");
    CHECK(source_check != NULL);
    CHECK(fclose(source_check) == 0);
    make_temp_dir(temp_dir);
    join_path(core_path, temp_dir, "rt_core_pal.o");
    join_path(daemon_path, temp_dir, "rt_host_daemon_pal.o");
    compile_object(root, core_source, core_path);
    compile_object(root, daemon_source, daemon_path);

    size_t core = object_tls_bytes(core_path);
    size_t daemon = object_tls_bytes(daemon_path);
    printf("static TLS bytes: rt_core_pal.o=%zu rt_host_daemon_pal.o=%zu\n", core, daemon);
    CHECK(core <= TLS_LIMIT_BYTES);
    CHECK(daemon <= TLS_LIMIT_BYTES);
    CHECK(remove(core_path) == 0);
    CHECK(remove(daemon_path) == 0);
#if defined(_WIN32)
    CHECK(RemoveDirectoryA(temp_dir) != 0);
#else
    CHECK(rmdir(temp_dir) == 0);
#endif
}

static size_t peak_rss_bytes(void) {
#if defined(_WIN32)
    PROCESS_MEMORY_COUNTERS counters = {0};
#if defined(PSAPI_VERSION) && PSAPI_VERSION == 1
    BOOL ok = GetProcessMemoryInfo(GetCurrentProcess(), &counters, sizeof counters);
#else
    BOOL ok = K32GetProcessMemoryInfo(GetCurrentProcess(), &counters, sizeof counters);
#endif
    return ok ? (size_t)counters.PeakWorkingSetSize : 0;
#else
    struct rusage usage;
    if (getrusage(RUSAGE_SELF, &usage) != 0) return 0;
#if defined(__APPLE__)
    return (size_t)usage.ru_maxrss;
#else
    return (size_t)usage.ru_maxrss * 1024u;
#endif
#endif
}

static void test_explicit_teardown(void) {
    void* first = kova_core_track_storage();
    CHECK(first != NULL);
    CHECK(kova_core_track_storage() == first);
    CHECK(kova_core_track_live_storage_count() == 1);
    kova_core_track_thread_teardown();
    kova_core_track_thread_teardown();
    CHECK(kova_core_track_live_storage_count() == 0);
    void* second = kova_core_track_storage();
    CHECK(second != NULL);
    CHECK(kova_core_track_storage() == second);
    CHECK(kova_core_track_live_storage_count() == 1);
    kova_core_track_thread_teardown();
    kova_core_track_thread_teardown();
    CHECK(kova_core_track_live_storage_count() == 0);
#if !defined(_WIN32)
    CHECK(kd_add(0) == 0);
    CHECK(kd_interests_live_storage_count() == 1);
    kd_interests_teardown();
    kd_interests_teardown();
    CHECK(kd_interests_live_storage_count() == 0);
    CHECK(kd_add(0) == 0);
    CHECK(kd_interests_live_storage_count() == 1);
    kd_interests_teardown();
    CHECK(kd_interests_live_storage_count() == 0);
#endif
}

typedef struct {
    unsigned index;
} churn_arg_t;

static void* churn_worker(void* raw) {
    churn_arg_t* arg = raw;
    void* storage = kova_core_track_storage();
    CHECK(storage != NULL);
    CHECK(kova_core_track_storage() == storage);
    volatile uint8_t* bytes = storage;
    for (size_t offset = 0; offset < KOVA_TRACK_STORAGE_BYTES; offset += 4096) {
        bytes[offset] = (uint8_t)((arg->index + offset) & 0xffu);
    }
    bytes[KOVA_TRACK_STORAGE_BYTES - 1] = (uint8_t)(arg->index & 0xffu);
#if !defined(_WIN32)
    CHECK(kd_add(-1) == -1);
    for (int i = 0; i < 4096; ++i) CHECK(kd_add(0) == i);
    CHECK(kd_add(0) == -1);
    (void)kd_poll(0);
    CHECK(kd_add(0) == 0);
#endif
    if ((arg->index % 7u) == 0u) {
        kova_core_track_thread_teardown();
        kova_core_track_thread_teardown();
        void* replacement = kova_core_track_storage();
        CHECK(replacement != NULL);
        CHECK(kova_core_track_storage() == replacement);
        ((volatile uint8_t*)replacement)[0] = 1;
    }
#if !defined(_WIN32)
    if ((arg->index % 11u) == 0u) {
        kd_interests_teardown();
        kd_interests_teardown();
        CHECK(kd_add(0) == 0);
    }
#endif
    return NULL;
}

#if defined(_WIN32)
static DWORD WINAPI churn_worker_windows(LPVOID raw) {
    CHECK(churn_worker(raw) == NULL);
    return 0;
}

typedef HANDLE test_thread_t;

static test_thread_t start_churn_thread(churn_arg_t* arg) {
    HANDLE thread = CreateThread(NULL, 0, churn_worker_windows, arg, 0, NULL);
    CHECK(thread != NULL);
    return thread;
}

static void join_churn_thread(test_thread_t thread) {
    CHECK(WaitForSingleObject(thread, INFINITE) == WAIT_OBJECT_0);
    CHECK(CloseHandle(thread) != 0);
}
#else
typedef pthread_t test_thread_t;

static test_thread_t start_churn_thread(churn_arg_t* arg) {
    pthread_t thread;
    CHECK(pthread_create(&thread, NULL, churn_worker, arg) == 0);
    return thread;
}

static void join_churn_thread(test_thread_t thread) {
    CHECK(pthread_join(thread, NULL) == 0);
}
#endif

static void test_thread_churn(void) {
    size_t before = peak_rss_bytes();
    for (unsigned i = 0; i < CHURN_THREADS; ++i) {
        churn_arg_t arg = {i};
        test_thread_t thread = start_churn_thread(&arg);
        join_churn_thread(thread);
    }
    size_t after = peak_rss_bytes();
    printf("thread churn: %d threads, peak RSS %zu -> %zu bytes\n", CHURN_THREADS, before,
           after);
    CHECK(kova_core_track_live_storage_count() == 0);
#if !defined(_WIN32)
    CHECK(kd_interests_live_storage_count() == 0);
#endif
    CHECK(after > 0);
#if defined(KOVA_TEST_LSAN)
    CHECK(__lsan_do_recoverable_leak_check() == 0);
#else
    CHECK(after <= CHURN_RSS_LIMIT_BYTES);
#endif
}

#if !defined(_WIN32)
#ifndef PTHREAD_DESTRUCTOR_ITERATIONS
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif

typedef struct {
    pthread_key_t competing_key;
    unsigned passes;
    unsigned reentries;
} competing_destructor_ctx_t;

static void competing_destructor(void* raw) {
    competing_destructor_ctx_t* ctx = raw;
    ctx->passes += 1;
    if (ctx->passes >= 2) {
        void* storage = kova_core_track_storage();
        CHECK(storage == NULL);
        CHECK(kova_core_track_storage() == storage);
        CHECK(kova_core_track_live_storage_count() == 0);
        CHECK(kd_add(0) == -1);
        CHECK(kd_poll(0) == 0);
        CHECK(kd_interests_live_storage_count() == 0);
        ctx->reentries += 1;
    }
    if (ctx->passes < PTHREAD_DESTRUCTOR_ITERATIONS) {
        CHECK(pthread_setspecific(ctx->competing_key, ctx) == 0);
    }
}

static void* competing_destructor_worker(void* raw) {
    competing_destructor_ctx_t* ctx = raw;
    void* storage = kova_core_track_storage();
    CHECK(storage != NULL);
    CHECK(kova_core_track_storage() == storage);
    CHECK(kova_core_track_live_storage_count() == 1);
    CHECK(kd_add(0) == 0);
    CHECK(kd_interests_live_storage_count() == 1);
    CHECK(pthread_setspecific(ctx->competing_key, ctx) == 0);
    return NULL;
}

static void test_competing_pthread_destructor(void) {
    competing_destructor_ctx_t ctx = {0};
    CHECK(pthread_key_create(&ctx.competing_key, competing_destructor) == 0);
    pthread_t thread;
    CHECK(pthread_create(&thread, NULL, competing_destructor_worker, &ctx) == 0);
    CHECK(pthread_join(thread, NULL) == 0);
    CHECK(ctx.passes == PTHREAD_DESTRUCTOR_ITERATIONS);
    CHECK(ctx.reentries == PTHREAD_DESTRUCTOR_ITERATIONS - 1);
    CHECK(kova_core_track_live_storage_count() == 0);
    CHECK(kd_interests_live_storage_count() == 0);
    CHECK(pthread_key_delete(ctx.competing_key) == 0);
}
#else
typedef struct {
    DWORD fls_key;
    uintptr_t storage_address;
    void* exit_storage;
    size_t exit_live_count;
    unsigned calls;
} windows_competing_destructor_ctx_t;

static void CALLBACK windows_competing_destructor(PVOID raw) {
    windows_competing_destructor_ctx_t* ctx = raw;
    ctx->calls += 1;
    ctx->exit_storage = kova_core_track_storage();
    ctx->exit_live_count = kova_core_track_live_storage_count();
}

static DWORD WINAPI windows_competing_destructor_worker(LPVOID raw) {
    windows_competing_destructor_ctx_t* ctx = raw;
    void* storage = kova_core_track_storage();
    CHECK(storage != NULL);
    CHECK(kova_core_track_storage() == storage);
    CHECK(kova_core_track_live_storage_count() == 1);
    ctx->storage_address = (uintptr_t)storage;
    CHECK(FlsSetValue(ctx->fls_key, ctx) != 0);
    return 0;
}

static void test_competing_windows_destructor(void) {
    windows_competing_destructor_ctx_t ctx = {0};
    ctx.fls_key = FlsAlloc(windows_competing_destructor);
    CHECK(ctx.fls_key != FLS_OUT_OF_INDEXES);
    HANDLE thread = CreateThread(NULL, 0, windows_competing_destructor_worker, &ctx, 0, NULL);
    CHECK(thread != NULL);
    CHECK(WaitForSingleObject(thread, INFINITE) == WAIT_OBJECT_0);
    CHECK(CloseHandle(thread) != 0);
    CHECK(ctx.calls == 1);
    CHECK((ctx.exit_storage == NULL && ctx.exit_live_count == 0) ||
          ((uintptr_t)ctx.exit_storage == ctx.storage_address && ctx.exit_live_count == 1));
    CHECK(kova_core_track_live_storage_count() == 0);
    CHECK(FlsFree(ctx.fls_key) != 0);
}
#endif

int main(void) {
    test_object_tls_sections();
    test_explicit_teardown();
#if defined(_WIN32)
    test_competing_windows_destructor();
#else
    test_competing_pthread_destructor();
#endif
    test_thread_churn();
    printf("test_rt_lazy_tls: passed\n");
    return 0;
}
