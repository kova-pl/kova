#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

#include "keel/runtime/rt_debug.h"

typedef struct {
    int64_t generation;
    intptr_t reader;
    bool active;
    bool waiting;
} kova_pal_signal_watch;

#if defined(_WIN32)
bool kova_pal_bcrypt_random(uint8_t* out, size_t len);
bool kova_pal_signal_endpoints(SOCKET ends[2]);
#else
bool kova_pal_signal_endpoints(int ends[2]);
#endif

void kova_pal_debug_discover_images(void);
const keel_debug_image_record_t* kova_pal_debug_image_record(uint32_t slot);
bool kova_pal_debug_read_frame(void* buffer, uintptr_t frame, uintptr_t low, uintptr_t high);
uint64_t kova_pal_debug_report_pc(uintptr_t pc);

uint32_t kova_debug_publish_image(const char* name, uint64_t base, uint64_t size, uint64_t slide,
                                   const char* build_id, uint32_t flags);
uint64_t kova_debug_main_image_base(void);
size_t kova_debug_walk_frames(uint64_t* pcs, size_t capacity, uintptr_t initial, uintptr_t low,
                              uintptr_t high, void* scratch);
void kova_debug_init_packet(keel_crash_packet_t* out, const char* kind, const char* message,
                             uint64_t thread, uint64_t timestamp, uint64_t base);
void kova_debug_expand_packet(keel_crash_packet_v2_t* out, const keel_crash_packet_t* base);

uint64_t kova_pal_debug_thread_id(void);
bool kova_pal_debug_stack_bounds(uintptr_t frame, uintptr_t* low, uintptr_t* high);

char* kova_pal_host_executable(void);
char* kova_pal_host_stdout_path(void);
char* kova_pal_host_realpath(const char* path);
char* kova_pal_host_resolve_leaf(const char* path, int32_t* is_link);
char* kova_pal_host_dir_next(int64_t directory, int64_t* kind);
FILE* kova_pal_host_open_binary(const char* path);
int64_t kova_pal_host_regular_size(FILE* file);
int32_t kova_pal_host_windows_seal(const char* path);
int32_t kova_pal_host_mode(const char* path);
int32_t kova_pal_host_chmod(const char* path, uint32_t mode);
int32_t kova_pal_host_setenv(const char* key, const char* value);
int64_t kova_pal_host_read(int fd, void* bytes, uint32_t count);
int64_t kova_pal_host_write(int fd, const char* text, uint32_t count);
intptr_t kova_pal_host_spawn(const char* path, const char* cwd, uintptr_t argv,
                             uintptr_t envp, int32_t mode);
int64_t kova_pal_host_wait(intptr_t child);
/* A successful poll or forced stop consumes the child handle. */
bool kova_pal_host_reaped(intptr_t child);
void kova_pal_host_stop(intptr_t child, bool force);
void kova_pal_host_reap(intptr_t child);
int64_t kova_pal_host_total_memory_bytes(void);
int64_t kova_pal_host_avail_memory_bytes(void);
void kova_pal_crypto_wipe(uint8_t* bytes, size_t len);
