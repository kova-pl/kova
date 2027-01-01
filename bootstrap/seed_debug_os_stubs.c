/* The portable seed and temporary Stage-1 need host I/O before the Kova
 * runtime exists. Keep their compatibility entry points in the seed link. */
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_host_os.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_mem.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova_pal_debug_os.h"

#include <stdlib.h>
#include <string.h>

static const char* take_text(char* raw, bool path) {
    if (!raw) return "";
    char* text = raw;
#if defined(_WIN32)
    if (path) {
        if (strncmp(text, "\\\\?\\UNC\\", 8) == 0) {
            text += 6;
            text[0] = '\\';
        } else if (strncmp(text, "\\\\?\\", 4) == 0) {
            text += 4;
        }
        for (char* p = text; *p; ++p) if (*p == '\\') *p = '/';
    }
#else
    (void)path;
#endif
    size_t len = strlen(text);
    char* out = keel_rt_alloc_cstr(len);
    if (out) memcpy(out, text, len + 1);
    free(raw);
    return out ? out : "";
}

const char* keel_rt_host_executable(void) {
    return take_text(kova_pal_host_executable(), true);
}

const char* keel_rt_host_stdout_path(void) {
    return take_text(kova_pal_host_stdout_path(), true);
}

const char* keel_rt_host_realpath(const char* path) {
    return take_text(kova_pal_host_realpath(path), true);
}

const char* keel_rt_host_resolve_leaf(const char* path, int32_t* is_link) {
    return take_text(kova_pal_host_resolve_leaf(path, is_link), true);
}

const char* keel_rt_host_dir_next(int64_t directory, int64_t* kind) {
    const char* name = take_text(kova_pal_host_dir_next(directory, kind), false);
    if (!*name && *kind > 0) *kind = -1;
    return name;
}

int32_t keel_rt_host_frozen_read(const char* path, int64_t limit, int64_t map_threshold,
                                int64_t view[2]) {
    (void)map_threshold;
    FILE* file = kova_pal_host_open_binary(path);
    if (!file) return -1;
    int32_t status = -2;
    int64_t length = kova_pal_host_regular_size(file);
    if (length >= 0) {
        if (length > limit || (uint64_t)length > SIZE_MAX) {
            status = -4;
        } else {
            size_t size = (size_t)length;
            void* data = size ? malloc(size) : NULL;
            if (size && !data) status = -3;
            else if (size && fread(data, 1, size, file) != size) free(data);
            else {
                view[0] = (int64_t)(intptr_t)data;
                view[1] = length;
                status = 0;
            }
        }
    }
    fclose(file);
    return status;
}

void keel_rt_host_frozen_release(int64_t address, int64_t length, int32_t mapped) {
    (void)length; (void)mapped;
    free((void*)(intptr_t)address);
}

int keel_rt_host_copy_executable(const char* source, const char* destination) {
#if defined(_WIN32)
    (void)source; (void)destination;
    return 0;
#else
    return keel_rt_host_executable_access(source) == 0 ? kova_pal_host_chmod(destination, 0755) : 0;
#endif
}

int keel_rt_host_copy_file_mode(const char* source, const char* destination) {
#if defined(_WIN32)
    (void)source; (void)destination;
    return 0;
#else
    int32_t mode = kova_pal_host_mode(source);
    return mode < 0 ? -1 : kova_pal_host_chmod(destination, (uint32_t)mode & 0777);
#endif
}

int keel_rt_host_seal_file(const char* path) {
#if defined(_WIN32)
    return kova_pal_host_windows_seal(path);
#else
    int32_t mode = kova_pal_host_mode(path);
    return mode < 0 ? -1 : kova_pal_host_chmod(path, (uint32_t)mode & ~0222u);
#endif
}

int keel_rt_host_seal_cache_file(const char* path) {
#if defined(_WIN32)
    return kova_pal_host_windows_seal(path);
#else
    return kova_pal_host_chmod(path, 0444);
#endif
}

int keel_rt_host_setenv(const char* key, const char* value) {
    if (!key || !*key || strchr(key, '=') || !value) return -1;
    return kova_pal_host_setenv(key, value);
}

int keel_rt_host_unsetenv(const char* key) {
    if (!key || !*key || strchr(key, '=')) return -1;
    return kova_pal_host_setenv(key, NULL);
}

static int64_t spawn(const char* path, const char* cwd, uintptr_t argv, uintptr_t envp, int32_t mode) {
    if (mode != 2 && fflush(NULL) != 0) return -1;
    intptr_t child = kova_pal_host_spawn(path, cwd && *cwd ? cwd : NULL, argv, envp, mode);
    if (child == -1) return -1;
    if (mode != 2) return kova_pal_host_wait(child);
    kova_pal_host_reap(child);
    return 0;
}

int64_t keel_rt_host_spawn(const char* path, const char* cwd, uintptr_t argv, uintptr_t envp) {
    return spawn(path, cwd, argv, envp, 0);
}

int64_t keel_rt_host_spawn_quiet(const char* path, const char* cwd, uintptr_t argv, uintptr_t envp) {
    return spawn(path, cwd, argv, envp, 1);
}

int64_t keel_rt_host_spawn_background(const char* path, uintptr_t argv, uintptr_t envp) {
    return spawn(path, NULL, argv, envp, 2);
}

int64_t keel_rt_host_read(int fd, void* bytes, int64_t count) {
    if (count < 0 || count > INT32_MAX) return -1;
    int64_t status;
    do { status = kova_pal_host_read(fd, bytes, (uint32_t)count); } while (status == -2);
    return status;
}

int64_t keel_rt_host_write(int fd, const char* bytes, int64_t count) {
    if (count < 0 || count > INT32_MAX) return -1;
    int64_t status;
    do { status = kova_pal_host_write(fd, bytes, (uint32_t)count); } while (status == -2);
    return status;
}

int64_t keel_rt_host_total_memory_bytes(void) { return kova_pal_host_total_memory_bytes(); }
int64_t keel_rt_host_avail_memory_bytes(void) { return kova_pal_host_avail_memory_bytes(); }

void keel_crypto_wipe_buffer(int64_t out) {
    if (!out) return;
    kova_pal_crypto_wipe((uint8_t*)keel_bytes_data(out), (size_t)keel_bytes_len(out));
    keel_bytes_commit(out, 0);
}

int32_t keel_crypto_random_buffer(int64_t out) {
    if (!out) return KEEL_CRYPTO_INVALID;
    keel_crypto_wipe_buffer(out);
    int64_t size = keel_bytes_capacity(out);
    int32_t status = keel_crypto_random_bytes((uint8_t*)keel_bytes_data(out), (size_t)size);
    if (!status) keel_bytes_commit(out, size);
    return status;
}

/* Optional CLI services and simulation are unavailable during bootstrap. */
int keel_rt_host_audit_write(const char* path, const char* record, int64_t length) {
    (void)path; (void)record; (void)length;
    return -1;
}

int keel_rt_host_unix_connect(const char* path, uint64_t deadline) {
    (void)path; (void)deadline;
    return -1;
}

int keel_rt_host_unix_transfer(int fd, void* data, int64_t length, int writing, uint64_t deadline) {
    (void)fd; (void)data; (void)length; (void)writing; (void)deadline;
    return -1;
}

int64_t keel_signal_watch_shutdown(void) { return KEEL_OS_ERROR; }
int64_t keel_signal_wait_current(int64_t watcher, int64_t deadline) {
    (void)watcher; (void)deadline;
    return KEEL_OS_CLOSED;
}
void keel_signal_close(int64_t watcher) { (void)watcher; }

extern int32_t kova_rt_process_run_ext(
    const uint8_t* argv_packed, size_t argv_bytes, size_t argc,
    const char* directory,
    const uint8_t* env_packed, size_t env_bytes, size_t envc,
    uint32_t stdio_flags,
    const uint8_t* stdin_data, size_t stdin_len,
    int64_t max_bytes, int64_t timeout_ns,
    int64_t* out_handle);
extern int64_t kova_rt_process_result_exit_code(int64_t handle);
extern int32_t kova_rt_process_result_signal(int64_t handle);
extern int32_t kova_rt_process_result_timed_out(int64_t handle);
extern int64_t kova_rt_process_result_len(int64_t handle, int32_t stream);
extern int64_t kova_rt_process_result_copy(int64_t handle, int32_t stream, int64_t bytes_handle);
extern void kova_rt_process_result_destroy(int64_t handle);

typedef struct {
    size_t argc;
    char** argv;
    size_t* lens;
    int64_t result_handle;
} seed_process_capture_t;

int32_t keel_process_run_at(const char* const argv[], const char* directory, size_t max_bytes,
                            uint64_t timeout, keel_cancel_state_t* cancel, keel_process_output_t* out) {
    (void)argv; (void)directory; (void)max_bytes; (void)timeout; (void)cancel; (void)out;
    return KEEL_OS_ERROR;
}
void keel_process_output_destroy(keel_process_output_t* out) { (void)out; }

int64_t keel_process_capture_create(int64_t argc) {
    if (argc <= 0 || argc > 65536) return 0;
    seed_process_capture_t* cap = calloc(1, sizeof(*cap));
    if (!cap) return 0;
    cap->argc = (size_t)argc;
    cap->argv = calloc(cap->argc, sizeof(char*));
    cap->lens = calloc(cap->argc, sizeof(size_t));
    if (!cap->argv || !cap->lens) {
        free(cap->argv);
        free(cap->lens);
        free(cap);
        return 0;
    }
    return (int64_t)(intptr_t)cap;
}

int32_t keel_process_capture_arg(int64_t handle, int64_t index, const char* arg, int64_t length) {
    if (!handle || index < 0 || !arg || length < 0) return KEEL_OS_INVALID;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    if ((size_t)index >= cap->argc || memchr(arg, 0, (size_t)length) != NULL) return KEEL_OS_INVALID;
    char* copy = malloc((size_t)length + 1);
    if (!copy) return KEEL_OS_ERROR;
    if (length > 0) memcpy(copy, arg, (size_t)length);
    copy[length] = '\0';
    free(cap->argv[index]);
    cap->argv[index] = copy;
    cap->lens[index] = (size_t)length;
    return 0;
}

static int seed_pack_capture_args(const seed_process_capture_t* cap, size_t start,
                                  uint8_t** out_buf, size_t* out_bytes, size_t* out_count) {
    *out_buf = NULL;
    *out_bytes = 0;
    *out_count = 0;
    if (!cap || start >= cap->argc) return 0;
    size_t total = 0;
    for (size_t i = start; i < cap->argc; ++i) {
        if (!cap->argv[i]) return KEEL_OS_INVALID;
        if (cap->lens[i] + 1 > SIZE_MAX - total) return KEEL_OS_INVALID;
        total += cap->lens[i] + 1;
    }
    uint8_t* buf = malloc(total ? total : 1);
    if (!buf) return KEEL_OS_ERROR;
    size_t off = 0;
    for (size_t i = start; i < cap->argc; ++i) {
        memcpy(buf + off, cap->argv[i], cap->lens[i] + 1);
        off += cap->lens[i] + 1;
    }
    *out_buf = buf;
    *out_bytes = total;
    *out_count = cap->argc - start;
    return 0;
}

int32_t keel_process_capture_run_with(int64_t handle, int64_t options, int64_t max_bytes, int64_t timeout) {
    if (!handle || max_bytes < 0 || timeout < 0) return KEEL_OS_INVALID;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    if (cap->result_handle != 0) {
        kova_rt_process_result_destroy(cap->result_handle);
        cap->result_handle = 0;
    }
    uint8_t* argv_packed = NULL;
    size_t argv_bytes = 0, argv_count = 0;
    int rc = seed_pack_capture_args(cap, 0, &argv_packed, &argv_bytes, &argv_count);
    if (rc != 0) return rc;

    const char* directory = NULL;
    uint8_t* env_packed = NULL;
    size_t env_bytes = 0, env_count = 0;
    if (options != 0) {
        seed_process_capture_t* opt = (seed_process_capture_t*)(intptr_t)options;
        if (opt->argc > 0) {
            if (!opt->argv[0]) {
                free(argv_packed);
                return KEEL_OS_INVALID;
            }
            if (opt->argv[0][0] != '\0') directory = opt->argv[0];
            rc = seed_pack_capture_args(opt, 1, &env_packed, &env_bytes, &env_count);
            if (rc != 0) {
                free(argv_packed);
                return rc;
            }
        }
    }

    int64_t res = 0;
    int32_t status = kova_rt_process_run_ext(
        argv_packed, argv_bytes, argv_count,
        directory,
        env_packed, env_bytes, env_count,
        0u, NULL, 0, max_bytes, timeout, &res);
    free(env_packed);
    free(argv_packed);
    if (status == 0) {
        cap->result_handle = res;
    } else if (res != 0) {
        kova_rt_process_result_destroy(res);
    }
    return status;
}

int32_t keel_process_capture_run(int64_t handle, int64_t max_bytes, int64_t timeout) {
    return keel_process_capture_run_with(handle, 0, max_bytes, timeout);
}

int64_t keel_process_capture_length(int64_t handle, int32_t stream) {
    if (!handle) return KEEL_OS_INVALID;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    if (!cap->result_handle) return 0;
    return kova_rt_process_result_len(cap->result_handle, stream == 0 ? 0 : 1);
}

int64_t keel_process_capture_copy(int64_t handle, int32_t stream, int64_t buffer) {
    if (!handle || !buffer) return KEEL_OS_INVALID;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    if (!cap->result_handle) return 0;
    return kova_rt_process_result_copy(cap->result_handle, stream == 0 ? 0 : 1, buffer);
}

int64_t keel_process_capture_exit_code(int64_t handle) {
    if (!handle) return -1;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    return cap->result_handle ? kova_rt_process_result_exit_code(cap->result_handle) : -1;
}

int32_t keel_process_capture_signal(int64_t handle) {
    if (!handle) return 0;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    return cap->result_handle ? kova_rt_process_result_signal(cap->result_handle) : 0;
}

int32_t keel_process_capture_timed_out(int64_t handle) {
    if (!handle) return 0;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    return cap->result_handle ? kova_rt_process_result_timed_out(cap->result_handle) : 0;
}

void keel_process_capture_destroy(int64_t handle) {
    if (!handle) return;
    seed_process_capture_t* cap = (seed_process_capture_t*)(intptr_t)handle;
    if (cap->result_handle) kova_rt_process_result_destroy(cap->result_handle);
    for (size_t i = 0; i < cap->argc; ++i) free(cap->argv[i]);
    free(cap->argv);
    free(cap->lens);
    free(cap);
}

uint64_t keel_sim_cap_clock_now_ns(uint64_t handle) { (void)handle; abort(); }
uint64_t keel_sim_cap_rng_next_u64(uint64_t handle) { (void)handle; abort(); }
bool keel_sim_chaos_chance(keel_sim_chaos_t* chaos, uint32_t ppm) {
    (void)chaos; (void)ppm;
    abort();
}
void keel_sim_chaos_trace(keel_sim_chaos_t* chaos, uint64_t event, uint64_t subject, uint64_t detail) {
    (void)chaos; (void)event; (void)subject; (void)detail;
    abort();
}
void keel_sim_chaos_observe(keel_sim_chaos_t* chaos, keel_sim_chaos_observation_t event,
                           uint64_t subject, uint64_t detail) {
    (void)chaos; (void)event; (void)subject; (void)detail;
    abort();
}

/* Crash capture is optional. Native fatal handling still prints diagnostics. */
uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                  const char* build_id, uint32_t flags) {
    (void)name; (void)base; (void)size; (void)slide; (void)build_id; (void)flags;
    return 0;
}
uint64_t kova_debug_main_image_base(void) { return 0; }
size_t kova_debug_walk_frames(uint64_t* pcs, size_t capacity, uintptr_t initial, uintptr_t low,
                              uintptr_t high, void* scratch) {
    (void)pcs; (void)capacity; (void)initial; (void)low; (void)high; (void)scratch;
    return 0;
}
void kova_debug_init_packet(keel_crash_packet_t* out, const char* kind, const char* message,
                            uint64_t thread, uint64_t timestamp, uint64_t base) {
    (void)kind; (void)message; (void)thread; (void)timestamp; (void)base;
    memset(out, 0, sizeof(*out));
}
void kova_debug_expand_packet(keel_crash_packet_v2_t* out, const keel_crash_packet_t* base) {
    (void)base;
    memset(out, 0, sizeof(*out));
}
size_t keel_debug_snapshot_images(keel_debug_image_record_t* out, size_t capacity) {
    (void)out; (void)capacity;
    return 0;
}
bool keel_debug_packet_v2_encode(const keel_crash_packet_v2_t* packet, uint8_t* wire, size_t size) {
    (void)packet; (void)wire; (void)size;
    return false;
}
bool keel_debug_fatal_trap_packet_encode(const keel_fatal_trap_packet_v1_t* packet,
                                        uint8_t* wire, size_t size) {
    (void)packet; (void)wire; (void)size;
    return false;
}
