#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_debug.h"
#include "keel/runtime/rt_internal.h"
#include "rt_atomic.h"
#include "kova_pal_debug_os.h"

#if defined(__linux__)
#include "keel/runtime/rt_obs_stub.h"
#pragma weak keel_obs_record_process_fatal
#endif

#if defined(_WIN32)
#include <intrin.h>
#include <fcntl.h>
#include <io.h>
#include <sys/stat.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <unistd.h>
#endif

#include <stdlib.h>
#include <time.h>
#if !defined(_WIN32)
#include <signal.h>
#include <sys/mman.h>
#include <sys/stat.h>
#if defined(__APPLE__)
#include <sys/ucontext.h>
#else
#include <ucontext.h>
#endif
#endif

#if defined(__linux__)
extern const unsigned char __ehdr_start[];
#endif

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "The native crash records use the little-endian wire layout"
#endif
_Static_assert(offsetof(keel_crash_packet_t, frames) == 368, "crash v1 frames");
_Static_assert(offsetof(keel_crash_packet_v2_t, images) == 376, "crash v2 images");
_Static_assert(offsetof(keel_crash_packet_v2_t, frames) == 3960, "crash v2 frames");
_Static_assert(sizeof(keel_fatal_trap_packet_v1_t) == 4768, "fatal trap payload");
_Static_assert(offsetof(keel_sim_chaos_t, on_event) == 96, "chaos callback ABI");
_Static_assert(sizeof(keel_crash_packet_t) == 632, "fixed in-memory crash packet");
_Static_assert(sizeof(keel_crash_packet_v2_t) == 4736, "crash v2 payload");
_Static_assert(sizeof(keel_debug_image_record_t) == 224, "crash image wire stride");
_Static_assert(sizeof(keel_crash_frame_v2_t) == 24, "crash frame wire stride");

/* The runtime's native root is initialized lazily. Only consult it after
 * explicit preparation, or when a virtual stack proves a carrier is bound. */
static atomic_bool native_key_ready;
#if !defined(KEEL_WASM_MINIMAL) && !defined(_WIN32)
static atomic_int crash_fd = -1;
static bool prepare_crash_altstack(void);
#endif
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
    kova_pal_debug_discover_images();
    if (!InitOnceExecuteOnce(&native_once, init_native_key, NULL, NULL)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           TlsSetValue(native_key, current.carrier);
#else
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0 && !prepare_crash_altstack())
        return false;
    if (pthread_once(&native_once, init_native_key)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           pthread_setspecific(native_key, current.carrier) == 0;
#endif
}

void keel_debug_prepare_thread_stack(void) {
#if !defined(_WIN32)
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0)
        (void)prepare_crash_altstack();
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

static uint64_t executable_base(void) {
#if defined(__APPLE__)
    return kova_debug_main_image_base();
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
typedef struct { uintptr_t previous, return_pc; } debug_frame_t;

static size_t walk_frames(uint64_t* pcs, size_t capacity, uintptr_t frame, uintptr_t low, uintptr_t high) {
    debug_frame_t scratch;
    return kova_debug_walk_frames(pcs, capacity, frame, low, high, &scratch);
}
#endif

#if !defined(KEEL_WASM_MINIMAL) && !defined(_WIN32)
size_t keel_debug_capture_pcs(uint64_t* pcs, size_t capacity) {
#if defined(__GNUC__)
    if (!pcs || !capacity) return 0;
    uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
    uintptr_t low = 0, high = 0;
    kova_pal_debug_stack_bounds(frame, &low, &high);
    uint64_t caller = kova_pal_debug_report_pc((uintptr_t)__builtin_return_address(0));
    size_t count = 0;
    if (caller) pcs[count++] = caller;
    return count + walk_frames(pcs + count, capacity - count, frame, low, high);
#else
    (void)pcs;
    (void)capacity;
    return 0;
#endif
}
#endif

void keel_debug_capture_packet(keel_crash_packet_t* out, const char* kind, const char* message) {
    if (!out) return;
    kova_debug_init_packet(out, kind, message, kova_pal_debug_thread_id(), keel_monotonic_now_ns(), executable_base());
    bool runtime_bound = native_is_prepared() || keel_carrier_bound() != NULL;
#if defined(__GNUC__) && !defined(_WIN32)
    uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
    uintptr_t low = 0, high = 0;
    runtime_bound |= kova_pal_debug_stack_bounds(frame, &low, &high);
    uint64_t caller = kova_pal_debug_report_pc((uintptr_t)__builtin_return_address(0));
    if (caller) out->frames[out->frame_count++] = caller;
    out->frame_count += (uint32_t)walk_frames(out->frames + out->frame_count,
                                             KEEL_CRASH_MAX_FRAMES - out->frame_count, frame, low, high);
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

void keel_debug_capture_packet_v2(keel_crash_packet_v2_t* out, const char* kind,
                                  const char* message) {
    if (!out) return;
    keel_crash_packet_t base;
    keel_debug_capture_packet(&base, kind, message);
    kova_debug_expand_packet(out, &base);
}

_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(int, ATOMIC_INT_LOCK_FREE),
               "signal capture requires lock-free integer atomics");
#if defined(_WIN32)
static atomic_int crash_fd = -1;
#endif
enum { CRASH_IDLE = 0, CRASH_WRITING = 1, CRASH_DONE = 2 };
static atomic_int crash_state = CRASH_IDLE;
/* Setup is serialized on the normal execution path only. */
static atomic_flag crash_setup = ATOMIC_FLAG_INIT;

static bool claim_crash_packet(void) {
    int expected = CRASH_IDLE;
    return atomic_compare_exchange_strong_explicit(&crash_state, &expected, CRASH_WRITING,
                                                    memory_order_acq_rel, memory_order_acquire);
}

static void finish_crash_packet(void) {
    atomic_store_explicit(&crash_state, CRASH_DONE, memory_order_release);
}

void keel_debug_wait_crash_packet(void) {
    /* A reentrant fault or a stuck write must still terminate the process. */
    for (unsigned i = 0; i < 500; ++i) {
        if (atomic_load_explicit(&crash_state, memory_order_acquire) != CRASH_WRITING) return;
#if defined(_WIN32)
        Sleep(1);
#else
        (void)nanosleep(&(struct timespec){.tv_nsec = 1000000}, NULL);
#endif
    }
}

static void close_crash_file(int fd) {
#if defined(_WIN32)
    (void)_close(fd);
#else
    (void)close(fd);
#endif
}

static int open_crash_file(const char* path) {
    if (!path || !*path) return -1;
#if defined(_WIN32)
    return _open(path, _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY | _O_NOINHERIT,
                 _S_IREAD | _S_IWRITE);
#else
    int fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC | O_NONBLOCK, 0600);
    if (fd < 0) return -1;
    struct stat info;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && ftruncate(fd, 0) == 0) return fd;
    close_crash_file(fd);
    return -1;
#endif
}

static void write_crash_file(int fd, const uint8_t* data, size_t size) {
    while (size) {
#if defined(_WIN32)
        int written = _write(fd, data, (unsigned int)size);
#else
        ssize_t written = write(fd, data, size);
        if (written < 0 && errno == EINTR) continue;
#endif
        if (written <= 0) return;
        data += written;
        size -= (size_t)written;
    }
}

#if !defined(_WIN32)
enum { CRASH_ALT_STACK_SIZE = 64 * 1024 };
static pthread_once_t crash_altstack_once = PTHREAD_ONCE_INIT;
static pthread_key_t crash_altstack_key;
static bool crash_altstack_key_ready;

static void release_crash_altstack(void* mem) {
    stack_t current;
    if (sigaltstack(NULL, &current) != 0) return;
    if (!(current.ss_flags & SS_DISABLE) && current.ss_sp == mem) {
        stack_t disabled = {.ss_flags = SS_DISABLE};
        if (sigaltstack(&disabled, NULL) != 0) return;
    }
    (void)munmap(mem, CRASH_ALT_STACK_SIZE);
}

static void create_crash_altstack_key(void) {
    crash_altstack_key_ready = pthread_key_create(&crash_altstack_key, release_crash_altstack) == 0;
}

static bool prepare_crash_altstack(void) {
    stack_t current;
    if (sigaltstack(NULL, &current) != 0) return false;
    if (!(current.ss_flags & SS_DISABLE) && current.ss_size >= CRASH_ALT_STACK_SIZE) return true;
    if (pthread_once(&crash_altstack_once, create_crash_altstack_key) || !crash_altstack_key_ready)
        return false;
    void* mem = pthread_getspecific(crash_altstack_key);
    const bool fresh = mem == NULL;
    if (fresh) {
        mem = mmap(NULL, CRASH_ALT_STACK_SIZE, PROT_READ | PROT_WRITE,
                   MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mem == MAP_FAILED) return false;
        if (pthread_setspecific(crash_altstack_key, mem) != 0) {
            (void)munmap(mem, CRASH_ALT_STACK_SIZE);
            return false;
        }
    }
    stack_t stack = {.ss_sp = mem, .ss_size = CRASH_ALT_STACK_SIZE};
    /* On failure the thread key still owns the mapping and a retry can reuse it. */
    return sigaltstack(&stack, NULL) == 0;
}

static uintptr_t interrupted_pc(const ucontext_t* context) {
#if defined(__APPLE__) && defined(__aarch64__)
    return (uintptr_t)__darwin_arm_thread_state64_get_pc(context->uc_mcontext->__ss);
#elif defined(__APPLE__) && defined(__x86_64__)
    return (uintptr_t)context->uc_mcontext->__ss.__rip;
#elif defined(__linux__) && defined(__aarch64__)
    return (uintptr_t)context->uc_mcontext.pc;
#elif defined(__linux__) && defined(__x86_64__)
    return (uintptr_t)context->uc_mcontext.gregs[REG_RIP];
#else
    (void)context;
    return 0;
#endif
}

static void capture_signal(int sig, siginfo_t* info, void* context) {
    (void)info;
#if defined(__linux__)
    if (sig == SIGABRT && keel_obs_record_process_fatal)
        keel_obs_record_process_fatal(KEEL_OBS_TRAP_SIGABRT, 0);
#endif
    int fd = atomic_load_explicit(&crash_fd, memory_order_acquire);
    if (fd >= 0 && claim_crash_packet()) {
        keel_crash_packet_t base = {0};
        base.module_base = executable_base();
        struct timespec time;
        if (clock_gettime(CLOCK_MONOTONIC, &time) == 0)
            base.timestamp_ns = (uint64_t)time.tv_sec * UINT64_C(1000000000) + (uint64_t)time.tv_nsec;
        /* Only trust the kernel-supplied register state. The interrupted
         * stack, carrier, async frame and cleanup chain may all be corrupt. */
        uint64_t pc = kova_pal_debug_report_pc(interrupted_pc(context));
        const char* kind = sig == SIGSEGV ? "SIGSEGV" : sig == SIGBUS ? "SIGBUS" :
                           sig == SIGILL ? "SIGILL" : "SIGABRT";
        kova_debug_init_packet(&base, kind, NULL, 0, base.timestamp_ns, base.module_base);
        if (pc) base.frames[base.frame_count++] = pc;
        keel_crash_packet_v2_t packet;
        uint8_t wire[KEEL_CRASH_PACKET_V2_WIRE_SIZE];
        kova_debug_expand_packet(&packet, &base);
        if (keel_debug_packet_v2_encode(&packet, wire, sizeof(wire)))
            write_crash_file(fd, wire, sizeof(wire));
        finish_crash_packet();
    } else {
        keel_debug_wait_crash_packet();
    }

    struct sigaction action = {.sa_handler = SIG_DFL};
    sigemptyset(&action.sa_mask);
    /* The signal stays blocked until sigreturn, which delivers the re-raise
     * to this thread with its default disposition (including core dumps). */
    if (sigaction(sig, &action, NULL) != 0 || raise(sig) != 0) _Exit(128 + sig);
}

static bool install_signal_actions(void) {
    static bool installed;
    if (installed) return true;
    const int signals[] = {SIGSEGV, SIGBUS, SIGILL, SIGABRT};
    struct sigaction old[sizeof(signals) / sizeof(signals[0])];
    struct sigaction action = {.sa_sigaction = capture_signal, .sa_flags = SA_SIGINFO | SA_ONSTACK};
    sigfillset(&action.sa_mask);
    for (size_t i = 0; i < sizeof(signals) / sizeof(signals[0]); ++i) {
        if (sigaction(signals[i], &action, &old[i]) != 0) {
            while (i) {
                --i;
                (void)sigaction(signals[i], &old[i], NULL);
            }
            return false;
        }
    }
    installed = true;
    return true;
}
#endif

bool keel_debug_install_crash_handlers(const char* out_path) {
    if (!out_path) out_path = getenv("KEEL_CRASH_OUT");
    if ((!out_path || !*out_path) && atomic_load_explicit(&crash_fd, memory_order_acquire) < 0)
        return false;
#if !defined(_WIN32)
    if (!prepare_crash_altstack()) return false;
#endif
    kova_pal_debug_discover_images();
    while (atomic_flag_test_and_set_explicit(&crash_setup, memory_order_acquire)) {}
    int fd = atomic_load_explicit(&crash_fd, memory_order_relaxed);
    if (fd < 0) {
        fd = open_crash_file(out_path);
        if (fd >= 0) atomic_store_explicit(&crash_fd, fd, memory_order_release);
    }
    bool ready = fd >= 0;
#if !defined(_WIN32)
    ready = ready && install_signal_actions();
#endif
    atomic_flag_clear_explicit(&crash_setup, memory_order_release);
    return ready;
}

bool keel_debug_crash_output_requested(void) {
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0) return true;
    const char* path = getenv("KEEL_CRASH_OUT");
    return path && *path;
}

void keel_debug_dump_fatal_trap(const keel_fatal_packet_t* fatal,
                               const keel_fatal_trap_summary_t* summary) {
    int fd = atomic_load_explicit(&crash_fd, memory_order_acquire);
    const char* path = fd < 0 ? getenv("KEEL_CRASH_OUT") : NULL;
    if ((fd < 0 && (!path || !*path)) || !claim_crash_packet()) {
        keel_debug_wait_crash_packet();
        return;
    }
    const bool local = fd < 0;
    if (local) {
        fd = open_crash_file(path);
        if (fd < 0) {
            finish_crash_packet();
            return;
        }
    }

    keel_crash_packet_t base = {0};
    if (fatal->pc_count == 0) {
        keel_debug_capture_packet(&base, fatal->kind, fatal->message);
    } else {
        kova_debug_init_packet(&base, fatal->kind, fatal->message, 0, 0, executable_base());
        base.frame_count = fatal->pc_count;
        for (uint32_t i = 0; i < fatal->pc_count; ++i) base.frames[i] = fatal->pcs[i];
    }
    base.domain_id = fatal->domain_id;
    base.task_id = fatal->task_id;
    base.thread_id = fatal->thread_id;
    base.timestamp_ns = fatal->timestamp_ns;
    keel_fatal_trap_packet_v1_t packet;
    kova_debug_expand_packet(&packet.crash, &base);
    packet.summary = *summary;
    uint8_t wire[KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE];
    if (keel_debug_fatal_trap_packet_encode(&packet, wire, sizeof(wire)))
        write_crash_file(fd, wire, sizeof(wire));
    if (local) close_crash_file(fd);
    finish_crash_packet();
}
