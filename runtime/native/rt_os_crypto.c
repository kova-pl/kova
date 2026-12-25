#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_os_crypto.h"
#include "kova/runtime/rt_internal.h"
#include "rt_atomic.h"
#include "kova_pal_debug_os.h"

#include <signal.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <ws2tcpip.h>
typedef SOCKET signal_fd_t;
#define SIGNAL_INVALID INVALID_SOCKET
#else
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <unistd.h>
#if defined(__linux__)
#include <sys/random.h>
#endif
typedef int signal_fd_t;
#define SIGNAL_INVALID (-1)
#endif

/* The handler may execute on any thread. Its atomic operations must compile
 * to lock-free instructions, including on the POSIX signal path. */
_Static_assert(KOVA_ATOMIC_ALWAYS_LOCK_FREE(unsigned int, ATOMIC_INT_LOCK_FREE),
               "lock-free signal references");
#if defined(_WIN32)
_Static_assert(KOVA_ATOMIC_ALWAYS_LOCK_FREE(signal_fd_t, ATOMIC_POINTER_LOCK_FREE),
               "lock-free signal socket");
#endif
static _Atomic(signal_fd_t) signal_writer = SIGNAL_INVALID;
static atomic_uint signal_writers;

static kova_pal_signal_watch signal_watch = { .reader = -1 };
#if !defined(_WIN32)
static struct sigaction saved_int, saved_term;
#endif

kova_pal_signal_watch* kova_pal_signal_state(void) { return &signal_watch; }

#if defined(_WIN32)
static SRWLOCK signal_gate = SRWLOCK_INIT;
void kova_pal_signal_lock(void) { AcquireSRWLockExclusive(&signal_gate); }
void kova_pal_signal_unlock(void) { ReleaseSRWLockExclusive(&signal_gate); }

static void signal_close_raw(signal_fd_t fd) { closesocket(fd); }

#else
static keel_os_mutex_t signal_gate = KEEL_OS_MUTEX_INITIALIZER;
void kova_pal_signal_lock(void) { pthread_mutex_lock(keel_os_mutex_native(&signal_gate)); }
void kova_pal_signal_unlock(void) { pthread_mutex_unlock(keel_os_mutex_native(&signal_gate)); }

static void signal_close_raw(signal_fd_t fd) { close(fd); }
#endif

static int32_t signal_enqueue(int sig) {
    unsigned char byte = (unsigned char)sig;
    /* Writers that can see the old fd must leave before close recycles it. */
    atomic_fetch_add(&signal_writers, 1);
    signal_fd_t fd = atomic_load(&signal_writer);
    int32_t result = KEEL_OS_CLOSED;
    if (fd != SIGNAL_INVALID) {
#if defined(_WIN32)
        int n = send(fd, (const char*)&byte, 1, 0);
        result = n == 1 || WSAGetLastError() == WSAEWOULDBLOCK ? 0 : KEEL_OS_ERROR;
#else
        ssize_t n;
        do { n = write(fd, &byte, 1); } while (n < 0 && errno == EINTR);
        result = n == 1 || errno == EAGAIN ? 0 : KEEL_OS_ERROR;
#endif
    }
    atomic_fetch_sub(&signal_writers, 1);
    return result;
}

#if defined(_WIN32)
static BOOL WINAPI console_handler(DWORD event) {
    int sig;
    switch (event) {
        case CTRL_C_EVENT: sig = SIGINT; break;
        case CTRL_BREAK_EVENT:
        case CTRL_CLOSE_EVENT:
        case CTRL_LOGOFF_EVENT:
        case CTRL_SHUTDOWN_EVENT: sig = SIGTERM; break;
        default: return FALSE;
    }
    int saved = WSAGetLastError();
    bool handled = signal_enqueue(sig) == 0;
    WSASetLastError(saved);
    return handled;
}

static bool signal_install(void) { return SetConsoleCtrlHandler(console_handler, TRUE) != 0; }
static void signal_uninstall(void) { SetConsoleCtrlHandler(console_handler, FALSE); }
#else
static void shutdown_handler(int sig) {
    int saved = errno;
    signal_enqueue(sig);
    errno = saved;
}

static bool signal_install(void) {
    struct sigaction action = { .sa_handler = shutdown_handler, .sa_flags = SA_RESTART };
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, &saved_int) != 0) return false;
    if (sigaction(SIGTERM, &action, &saved_term) == 0) return true;
    sigaction(SIGINT, &saved_int, NULL);
    return false;
}

static void signal_uninstall(void) {
    sigaction(SIGTERM, &saved_term, NULL);
    sigaction(SIGINT, &saved_int, NULL);
}
#endif

/* Call under the gate after uninstalling (or rolling back) the OS handler. */
static void signal_stop_writes(void) {
    signal_fd_t writer = atomic_exchange(&signal_writer, SIGNAL_INVALID);
    while (atomic_load(&signal_writers)) {
#if defined(_WIN32)
        SwitchToThread();
#else
        sched_yield();
#endif
    }
#if defined(_WIN32)
    shutdown(writer, SD_SEND);
#endif
    signal_close_raw(writer);
}

bool kova_pal_signal_start(void) {
    signal_fd_t ends[2] = { SIGNAL_INVALID, SIGNAL_INVALID };
    if (!kova_pal_signal_endpoints(ends)) return false;
    signal_watch.reader = (intptr_t)ends[0];
    atomic_store(&signal_writer, ends[1]);
    if (signal_install()) return true;
    signal_stop_writes();
    return false;
}

void kova_pal_signal_stop(void) {
    signal_uninstall();
    signal_stop_writes();
}

void kova_pal_signal_release(void) {
#if defined(_WIN32)
    WSACleanup();
#endif
}

int32_t kova_pal_signal_notify(int32_t sig) {
    return sig == SIGINT || sig == SIGTERM ? signal_enqueue(sig) : KEEL_OS_INVALID;
}

int32_t kova_pal_signal_read(intptr_t reader) {
    unsigned char byte;
#if defined(_WIN32)
    int n = recv((SOCKET)reader, (char*)&byte, 1, 0);
    if (n < 0 && WSAGetLastError() == WSAEWOULDBLOCK) return KEEL_OS_BUSY;
#else
    ssize_t n = read((int)reader, &byte, 1);
    if (n < 0 && (errno == EAGAIN || errno == EINTR)) return KEEL_OS_BUSY;
#endif
    return n == 1 ? byte : n == 0 ? KEEL_OS_CLOSED : KEEL_OS_ERROR;
}

void kova_pal_crypto_wipe(uint8_t* bytes, size_t len) {
    volatile uint8_t* p = bytes;
    while (len > 0) {
        *p++ = 0;
        --len;
    }
}

int32_t keel_crypto_random_bytes(uint8_t* out, size_t len) {
    if (!out && len) return KEEL_CRYPTO_INVALID;
#if defined(KEEL_CSPRNG_FAULT_INJECTION) && KEEL_CSPRNG_FAULT_INJECTION
    const char* failure = getenv("KEEL_CSPRNG_FAIL_TEST");
    if (failure && strcmp(failure, "1") == 0) goto fail;
#endif
    if (!len) return 0;
#if defined(__APPLE__)
    arc4random_buf(out, len);
#elif defined(__linux__)
    for (size_t at = 0; at < len;) {
        size_t chunk = len - at < (1U << 20) ? len - at : (1U << 20);
        ssize_t read = getrandom(out + at, chunk, 0);
        if (read < 0 && errno == EINTR) continue;
        if (read <= 0) goto fail;
        at += (size_t)read;
    }
#elif defined(_WIN32)
    if (!kova_pal_bcrypt_random(out, len)) goto fail;
#else
    goto fail;
#endif
    return 0;

#if (defined(KEEL_CSPRNG_FAULT_INJECTION) && KEEL_CSPRNG_FAULT_INJECTION) || !defined(__APPLE__)
fail:
    kova_pal_crypto_wipe(out, len);
    return KEEL_CRYPTO_SYSTEM;
#endif
}

static _Atomic(uint64_t) collection_seed_secret;
static _Atomic(uint64_t) collection_seed_nonce;

static uint64_t collection_seed_mix_u64(uint64_t bits) {
    bits = (bits ^ (bits >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    bits = (bits ^ (bits >> 27)) * UINT64_C(0x94d049bb133111eb);
    return bits ^ (bits >> 31);
}

static int64_t collection_seed_signed(uint64_t bits) {
    int64_t out = 0;
    memcpy(&out, &bits, sizeof(out));
    return out;
}

static bool collection_csprng_u64(uint64_t* out) {
    uint8_t raw[sizeof(uint64_t)];
    if (keel_crypto_random_bytes(raw, sizeof(raw)) != 0) {
        kova_pal_crypto_wipe(raw, sizeof(raw));
        return false;
    }
    uint64_t bits = 0;
    memcpy(&bits, raw, sizeof(bits));
    kova_pal_crypto_wipe(raw, sizeof(raw));
    *out = bits;
    return true;
}

static uint64_t collection_process_seed_secret(void) {
    uint64_t secret = atomic_load_explicit(&collection_seed_secret, memory_order_acquire);
    if (secret != 0) return secret;

    uint64_t candidate = 0;
    for (int attempt = 0; attempt < 4 && candidate == 0; ++attempt) {
        if (!collection_csprng_u64(&candidate)) {
            keel_trap("hash map seed entropy unavailable");
            return 0;
        }
    }
    if (candidate == 0) {
        keel_trap("hash map seed entropy unavailable");
        return 0;
    }

    uint64_t expected = 0;
    if (atomic_compare_exchange_strong_explicit(
            &collection_seed_secret, &expected, candidate,
            memory_order_acq_rel, memory_order_acquire)) {
        return candidate;
    }
    return expected;
}

int64_t keel_collection_default_seed(void) {
    const uint64_t secret = collection_process_seed_secret();
    if (secret == 0) {
        keel_trap("hash map seed entropy unavailable");
        return 0;
    }
    for (;;) {
        const uint64_t seq =
            atomic_fetch_add_explicit(&collection_seed_nonce, UINT64_C(1), memory_order_relaxed) + 1U;
        const uint64_t mixed = collection_seed_mix_u64(
            secret ^ (seq * UINT64_C(0x9e3779b97f4a7c15)));
        if (mixed != 0) return collection_seed_signed(mixed);
    }
}
