#define _GNU_SOURCE
#include "keel/runtime/rt_debug.h"
#include "keel/runtime/rt_internal.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

#if defined(_WIN32)
#include <intrin.h>
#else
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>
extern char** environ;
#endif

#if defined(__APPLE__)
#include <mach-o/ldsyms.h>
#elif defined(__linux__)
#include <sys/syscall.h>
#include <sys/uio.h>
extern const unsigned char __ehdr_start[];
#endif

_Static_assert(sizeof(keel_crash_packet_t) == 632, "fixed in-memory crash packet");
_Static_assert(KEEL_CRASH_PACKET_WIRE_SIZE == sizeof(keel_crash_packet_t) + 4,
               "crash packet wire layout");

/* The runtime's native root is initialized lazily. Only consult it after
 * explicit preparation, or when a virtual stack proves a carrier is bound. */
static atomic_bool native_key_ready;
#if defined(_WIN32)
static INIT_ONCE native_once = INIT_ONCE_STATIC_INIT;
static DWORD native_key = TLS_OUT_OF_INDEXES;

static BOOL CALLBACK init_native_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    native_key = TlsAlloc();
    atomic_store_explicit(&native_key_ready, native_key != TLS_OUT_OF_INDEXES, memory_order_release);
    return TRUE;
}
#else
static pthread_once_t native_once = PTHREAD_ONCE_INIT;
static pthread_key_t native_key;

static void init_native_key(void) {
    atomic_store_explicit(&native_key_ready, pthread_key_create(&native_key, NULL) == 0,
                          memory_order_release);
}
#endif

bool keel_debug_prepare_thread(void) {
    keel_current_carrier_t current = keel_current_carrier();
    if (current.hooks->is_coro || keel_exec_legacy_coro(current.carrier)->fn) return false;
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&native_once, init_native_key, NULL, NULL)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           TlsSetValue(native_key, current.carrier);
#else
    if (pthread_once(&native_once, init_native_key)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           pthread_setspecific(native_key, current.carrier) == 0;
#endif
}

static bool native_is_prepared(void) {
    if (!atomic_load_explicit(&native_key_ready, memory_order_acquire)) return false;
#if defined(_WIN32)
    return TlsGetValue(native_key) != NULL;
#else
    return pthread_getspecific(native_key) != NULL;
#endif
}

static void copy_text(char* dst, size_t size, const char* src) {
    if (!src) return;
    for (size_t i = 0; i + 1 < size && src[i]; ++i) dst[i] = src[i];
}

static uint64_t thread_id(void) {
#if defined(__APPLE__)
    uint64_t tid = 0;
    if (pthread_threadid_np(NULL, &tid) == 0) return tid;
#elif defined(__linux__)
    return (uint64_t)syscall(SYS_gettid);
#endif
#if !defined(__linux__)
    keel_os_thread_id_t native = keel_os_thread_id();
    uint64_t raw = 0;
    _Static_assert(sizeof(native) <= sizeof(raw), "unsupported thread ID width");
    memcpy(&raw, &native, sizeof(native));
    return raw;
#endif
}

static uint64_t executable_base(void) {
#if defined(__APPLE__)
    return (uintptr_t)&_mh_execute_header;
#elif defined(__linux__)
    return (uintptr_t)__ehdr_start;
#elif defined(_WIN32)
    extern IMAGE_DOS_HEADER __ImageBase;
    return (uintptr_t)&__ImageBase;
#else
    return 0;
#endif
}

#if defined(__GNUC__) && !defined(_WIN32)
typedef struct {
    uintptr_t previous;
    uintptr_t return_pc;
} debug_frame_t;

static bool in_stack(uintptr_t frame, uintptr_t low, uintptr_t high) {
    return frame >= low && frame <= high && high - frame >= sizeof(debug_frame_t) &&
           frame % _Alignof(debug_frame_t) == 0;
}

static uint64_t raw_pc(uintptr_t pc) {
#if defined(__arm64e__)
    return (uintptr_t)__builtin_ptrauth_strip((void*)pc, 0);
#else
    return pc;
#endif
}

static bool read_frame(debug_frame_t* out, uintptr_t frame, uintptr_t low, uintptr_t high) {
    if (high && !in_stack(frame, low, high)) return false;
#if defined(__linux__)
    if (!high) {
        /* Native Linux stack queries can allocate (especially for main).
         * A kernel copy stops at unreadable memory without faulting here. */
        struct iovec local = {out, sizeof(*out)};
        struct iovec remote = {(void*)frame, sizeof(*out)};
        return syscall(SYS_process_vm_readv, getpid(), &local, 1UL, &remote, 1UL, 0UL) ==
               (ssize_t)sizeof(*out);
    }
#else
    if (!high) return false;
#endif
    memcpy(out, (const void*)frame, sizeof(*out));
    return true;
}

static void walk_frames(keel_crash_packet_t* packet, uintptr_t frame, uintptr_t low, uintptr_t high) {
    debug_frame_t record;
    if (!read_frame(&record, frame, low, high)) return;
    while (packet->frame_count < KEEL_CRASH_MAX_FRAMES) {
        if (record.previous <= frame || record.previous - frame > KEEL_CORO_STACK_SIZE ||
            record.previous % _Alignof(debug_frame_t) != 0) break;
        frame = record.previous;
        if (!read_frame(&record, frame, low, high)) break;
        uint64_t pc = raw_pc(record.return_pc);
        if (!pc) break;
        packet->frames[packet->frame_count++] = pc;
    }
}
#endif

void keel_debug_capture_packet(keel_crash_packet_t* out, const char* kind, const char* message) {
    if (!out) return;
    memset(out, 0, sizeof(*out));
    out->magic = KEEL_CRASH_PACKET_MAGIC;
    out->version = KEEL_CRASH_PACKET_VERSION;
    out->thread_id = thread_id();
    out->timestamp_ns = keel_monotonic_now_ns();
    out->module_base = executable_base();
    copy_text(out->kind, sizeof(out->kind), kind);
    copy_text(out->message, sizeof(out->message), message);

    bool runtime_bound = native_is_prepared();
#if defined(__GNUC__) && !defined(_WIN32)
    uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
    uintptr_t low = 0, high = 0;
    keel_machine_ctx_t stack;
    stack.stack_bytes = 0;
#if defined(__APPLE__)
    pthread_t self = pthread_self();
    high = (uintptr_t)pthread_get_stackaddr_np(self);
    low = high - pthread_get_stacksize_np(self);
    /* The original pthread stack stays the same when a virtual stack runs.
     * Avoid even touching runtime TLS on a cold native thread. */
    if (!in_stack(frame, low, high)) keel_carrier_copy_stack_bounds(&stack);
#elif defined(__linux__)
    /* The statically linked Linux runtime has loader-initialized TLS. */
    keel_carrier_copy_stack_bounds(&stack);
#endif
    if (stack.stack_bytes) {
        low = (uintptr_t)stack.stack_bottom;
        high = low + stack.stack_bytes;
        runtime_bound = true;
    }
    uint64_t caller = raw_pc((uintptr_t)__builtin_return_address(0));
    if (caller) out->frames[out->frame_count++] = caller;
    walk_frames(out, frame, low, high);
#elif defined(_WIN32)
    /* The bound-carrier probe writes its fields for Windows Fibers as well,
     * even though the runtime leaves their OS-managed stack bounds at zero. */
    keel_machine_ctx_t stack;
    stack.stack_bytes = SIZE_MAX;
    keel_carrier_copy_stack_bounds(&stack);
    runtime_bound |= stack.stack_bytes != SIZE_MAX;
#if defined(_MSC_VER)
    out->frames[out->frame_count++] = (uintptr_t)_ReturnAddress();
#elif defined(__GNUC__)
    out->frames[out->frame_count++] = (uintptr_t)__builtin_return_address(0);
#endif
#endif

    if (runtime_bound) {
        keel_current_carrier_t current = keel_current_carrier();
        const keel_context_frame_t* context = keel_current_frame();
        if (context->domain) out->domain_id = context->domain->domain_id;
        if (current.hooks->is_coro) out->carrier_kind = KEEL_CRASH_CARRIER_VTHREAD;
        if (keel_exec_legacy_coro(current.carrier)->fn) out->task_id = (uintptr_t)current.carrier;
    }
}

static bool valid_packet(const keel_crash_packet_t* packet) {
    return packet && packet->magic == KEEL_CRASH_PACKET_MAGIC &&
           packet->version == KEEL_CRASH_PACKET_VERSION &&
           packet->carrier_kind <= KEEL_CRASH_CARRIER_VTHREAD &&
           packet->frame_count <= KEEL_CRASH_MAX_FRAMES;
}

static void write_le(uint8_t** dest, uint64_t value, size_t bytes) {
    while (bytes--) {
        *(*dest)++ = (uint8_t)value;
        value >>= 8;
    }
}

static uint64_t read_le(const uint8_t** src, size_t bytes) {
    uint64_t value = 0;
    for (size_t i = 0; i < bytes; ++i) value |= (uint64_t)*(*src)++ << (8 * i);
    return value;
}

static uint32_t checksum(const uint8_t* data, size_t size) {
    uint32_t crc = UINT32_MAX;
    while (size--) {
        crc ^= *data++;
        for (unsigned bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ (UINT32_C(0xedb88320) & (0u - (crc & 1u)));
        }
    }
    return ~crc;
}

bool keel_debug_packet_encode(const keel_crash_packet_t* packet, uint8_t* wire, size_t size) {
    if (!valid_packet(packet) || !wire || size < KEEL_CRASH_PACKET_WIRE_SIZE) return false;
    memset(wire, 0, KEEL_CRASH_PACKET_WIRE_SIZE);
    uint8_t* cursor = wire;
    write_le(&cursor, packet->magic, 4);
    write_le(&cursor, packet->version, 4);
    write_le(&cursor, packet->domain_id, 8);
    write_le(&cursor, packet->task_id, 8);
    write_le(&cursor, packet->thread_id, 8);
    write_le(&cursor, packet->carrier_kind, 4);
    write_le(&cursor, packet->frame_count, 4);
    write_le(&cursor, packet->timestamp_ns, 8);
    copy_text((char*)cursor, sizeof(packet->kind), packet->kind);
    cursor += sizeof(packet->kind);
    copy_text((char*)cursor, sizeof(packet->message), packet->message);
    cursor += sizeof(packet->message);
    for (size_t i = 0; i < KEEL_CRASH_MAX_FRAMES; ++i) {
        write_le(&cursor, i < packet->frame_count ? packet->frames[i] : 0, 8);
    }
    write_le(&cursor, packet->module_base, 8);
    write_le(&cursor, checksum(wire, (size_t)(cursor - wire)), 4);
    return true;
}

bool keel_debug_packet_decode(keel_crash_packet_t* out, const uint8_t* wire, size_t size) {
    if (!out || !wire || size != KEEL_CRASH_PACKET_WIRE_SIZE) return false;
    const uint8_t* check = wire + size - 4;
    if (read_le(&check, 4) != checksum(wire, size - 4)) return false;
    const uint8_t* cursor = wire;
    keel_crash_packet_t packet = {0};
    packet.magic = (uint32_t)read_le(&cursor, 4);
    packet.version = (uint32_t)read_le(&cursor, 4);
    packet.domain_id = read_le(&cursor, 8);
    packet.task_id = read_le(&cursor, 8);
    packet.thread_id = read_le(&cursor, 8);
    packet.carrier_kind = (uint32_t)read_le(&cursor, 4);
    packet.frame_count = (uint32_t)read_le(&cursor, 4);
    if (!valid_packet(&packet)) return false;
    packet.timestamp_ns = read_le(&cursor, 8);
    copy_text(packet.kind, sizeof(packet.kind), (const char*)cursor);
    cursor += sizeof(packet.kind);
    copy_text(packet.message, sizeof(packet.message), (const char*)cursor);
    cursor += sizeof(packet.message);
    for (size_t i = 0; i < KEEL_CRASH_MAX_FRAMES; ++i) {
        uint64_t pc = read_le(&cursor, 8);
        if (i < packet.frame_count) packet.frames[i] = pc;
    }
    packet.module_base = read_le(&cursor, 8);
    *out = packet;
    return true;
}

static const char* module_name(const char* path) {
    if (!path || !*path) return "<unknown>";
    const char* name = strrchr(path, '/');
#if defined(_WIN32)
    const char* backslash = strrchr(path, '\\');
    if (backslash && (!name || backslash > name)) name = backslash;
#endif
    return name ? name + 1 : path;
}

#if !defined(_WIN32)
static bool start_symbolizer(char* const argv[], const int fds[2], pid_t* pid) {
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions)) return false;
    int err = posix_spawn_file_actions_addclose(&actions, fds[0]);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, fds[1], STDOUT_FILENO);
    if (!err && fds[1] != STDOUT_FILENO) err = posix_spawn_file_actions_addclose(&actions, fds[1]);
    if (!err) err = posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    if (!err) err = posix_spawnp(pid, argv[0], &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    return err == 0;
}

static bool read_symbolizer(char* const argv[], char* result, size_t size) {
    int fds[2];
    if (pipe(fds)) return false;

    pid_t pid;
    bool started = fcntl(fds[0], F_SETFD, FD_CLOEXEC) == 0 &&
                   fcntl(fds[1], F_SETFD, FD_CLOEXEC) == 0 &&
                   start_symbolizer(argv, fds, &pid);
    close(fds[1]);
    if (!started) {
        close(fds[0]);
        return false;
    }

    size_t used = 0;
    char chunk[256];
    ssize_t n;
    do {
        n = read(fds[0], chunk, sizeof(chunk));
        if (n > 0) {
            size_t space = size - 1 - used;
            size_t copied = (size_t)n < space ? (size_t)n : space;
            memcpy(result + used, chunk, copied);
            used += copied;
        }
    } while (n > 0 || (n < 0 && errno == EINTR));
    close(fds[0]);

    int status;
    pid_t waited;
    do {
        waited = waitpid(pid, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (n < 0 || waited != pid || !WIFEXITED(status) || WEXITSTATUS(status) != 0) return false;

    while (used && (result[used - 1] == '\n' || result[used - 1] == '\r')) --used;
    result[used] = '\0';
    return used && strncmp(result, "??", 2) != 0 && strncmp(result, "0x", 2) != 0;
}

static bool offline_symbol(const char* path, uint64_t base, uint64_t pc, char* out, size_t size) {
    /* Return addresses refer to the instruction after the call. Resolve a
     * byte inside the call so DWARF can report the call site. */
    uint64_t address = pc > base ? pc - 1 : pc;
    char addr[2 + 16 + 1];
#if defined(__APPLE__)
#if defined(__aarch64__)
    char arch[] = "arm64";
#else
    char arch[] = "x86_64";
#endif
    char load[sizeof(addr)];
    snprintf(load, sizeof(load), "0x%" PRIx64, base);
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address);
    char* argv[] = {"atos", "-arch", arch, "-o", (char*)path, "-l", load, addr, NULL};
#else
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address - base);
    char* argv[] = {"llvm-symbolizer", "--relative-address", "--no-inlines", "--pretty-print",
                    "--obj", (char*)path, addr, NULL};
#endif
    return read_symbolizer(argv, out, size);
}
#endif

size_t keel_debug_symbolize_frame(const keel_crash_packet_t* packet, size_t frame_index,
                                  const keel_debug_image_t* image, char* out, size_t size) {
    if (size && !out) return 0;
    if (size) out[0] = '\0';
    if (!valid_packet(packet) || frame_index >= packet->frame_count) return 0;

    uint64_t pc = packet->frames[frame_index];
    uint64_t offset = pc;
    const char* module = "<unknown>";
    const char* symbol = NULL;
#if !defined(_WIN32)
    char offline[512];
#endif
    if (image && pc >= packet->module_base && pc - packet->module_base < image->mapped_size) {
        module = module_name(image->path);
        offset = pc - packet->module_base;
#if !defined(_WIN32)
        if (image->path && *image->path &&
            offline_symbol(image->path, packet->module_base, pc, offline, sizeof(offline))) {
            symbol = offline;
        }
#endif
    }
#if !defined(_WIN32)
    if (!image && pc && pc <= UINTPTR_MAX) {
        Dl_info info;
        if (dladdr((const void*)(uintptr_t)(pc - 1), &info)) {
            module = module_name(info.dli_fname);
            offset = pc - (uintptr_t)info.dli_fbase;
            symbol = info.dli_sname;
        }
    }
#endif
    int count = symbol ? snprintf(out, size, "%s (%s+0x%" PRIx64 ")", symbol, module, offset)
                       : snprintf(out, size, "%s+0x%" PRIx64, module, offset);
    return count > 0 ? (size_t)count : 0;
}

static void append(char* out, size_t size, size_t* used, const char* format, ...) {
    size_t remaining = *used < size ? size - *used : 0;
    va_list args;
    va_start(args, format);
    int count = vsnprintf(remaining ? out + *used : NULL, remaining, format, args);
    va_end(args);
    if (count > 0) *used += (size_t)count;
}

size_t keel_debug_format_packet(const keel_crash_packet_t* packet, const keel_debug_image_t* image,
                                char* out, size_t size) {
    if (size && !out) return 0;
    if (size) out[0] = '\0';
    if (!valid_packet(packet)) return 0;

    size_t used = 0;
    append(out, size, &used,
           "%.64s: %.256s\ncarrier=%s domain=%" PRIu64 " task=%" PRIu64
           " thread=%" PRIu64 " timestamp_ns=%" PRIu64 "\n",
           packet->kind, packet->message,
           packet->carrier_kind == KEEL_CRASH_CARRIER_VTHREAD ? "vthread" : "os",
           packet->domain_id, packet->task_id, packet->thread_id, packet->timestamp_ns);
    for (size_t i = 0; i < packet->frame_count; ++i) {
        char symbol[768];
        keel_debug_symbolize_frame(packet, i, image, symbol, sizeof(symbol));
        append(out, size, &used, "#%zu 0x%" PRIx64 " %s\n", i, packet->frames[i], symbol);
    }
    return used;
}
