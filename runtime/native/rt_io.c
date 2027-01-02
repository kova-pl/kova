#if !defined(_WIN32) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if defined(_WIN32)
#include <winsock2.h>
#include <windows.h>
#include <winternl.h>
#endif

#include <errno.h>
#include <limits.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "kova/runtime/rt_io.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_internal.h"
#include "kova_pal_io.h"
#include "rt_sched_precise.h"
#if !defined(_WIN32)
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <sys/stat.h>
#endif
#if defined(__linux__)
#include <linux/io_uring.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>
#elif !defined(_WIN32)
#include <aio.h>
#include <sys/event.h>
#include <unistd.h>
#endif

int keel_pal_clamp_legacy_ms(uint64_t ns) {
    if (ns == UINT64_MAX) return -1;
    if (ns == 0u) return 0;
    uint64_t ms = (ns / 1000000ULL) + ((ns % 1000000ULL) != 0ULL ? 1ULL : 0ULL);
    if (ms < 1ULL) ms = 1ULL;
    return ms > (uint64_t)INT_MAX ? INT_MAX : (int)ms;
}

void keel_pal_clamp_timespec_ns(uint64_t ns, int64_t* out_sec, int64_t* out_nsec) {
    if (!out_sec || !out_nsec) return;
    if (ns == 0u) {
        *out_sec = 0;
        *out_nsec = 0;
        return;
    }
    uint64_t clamped = ns < 1ULL ? 1ULL : ns;
    *out_sec = (int64_t)(clamped / 1000000000ULL);
    *out_nsec = (int64_t)(clamped % 1000000000ULL);
}

#if defined(__linux__)
#ifndef SYS_epoll_pwait2
#if defined(__x86_64__) || defined(__aarch64__)
#define SYS_epoll_pwait2 441
#endif
#endif

#if defined(SYS_epoll_pwait2)
static _Atomic int s_pwait2_state;
#endif

int keel_pal_epoll_wait_tiered(int epfd, struct epoll_event* events, int maxevents, uint64_t ns) {
#if defined(SYS_epoll_pwait2)
    int st = atomic_load_explicit(&s_pwait2_state, memory_order_relaxed);
    if (st >= 0) {
        struct timespec ts;
        struct timespec* tsp = NULL;
        if (ns != UINT64_MAX) {
            int64_t sec = 0, nsec = 0;
            keel_pal_clamp_timespec_ns(ns, &sec, &nsec);
            ts.tv_sec = (time_t)sec;
            ts.tv_nsec = (long)nsec;
            tsp = &ts;
        }
        long rc = syscall(SYS_epoll_pwait2, epfd, events, maxevents, tsp, NULL, (size_t)8);
        if (rc >= 0 || (errno != ENOSYS && errno != EPERM)) {
            if (st == 0) atomic_store_explicit(&s_pwait2_state, 1, memory_order_relaxed);
            return (int)rc;
        }
        atomic_store_explicit(&s_pwait2_state, -1, memory_order_relaxed);
    }
#endif
    return epoll_wait(epfd, events, maxevents, keel_pal_clamp_legacy_ms(ns));
}
#endif

int kova_pal_timer_capability(void) {
#if defined(__linux__) && defined(SYS_epoll_pwait2)
    // Probe with a valid epoll descriptor. A blocked or absent syscall
    // cannot certify the legacy millisecond fallback.
    if (!atomic_load(&s_pwait2_state)) {
        int fd = epoll_create1(EPOLL_CLOEXEC);
        if (fd < 0) return KOVA_NO_TIMER;
        struct epoll_event event;
        int rc = keel_pal_epoll_wait_tiered(fd, &event, 1, 0);
        close(fd);
        if (rc < 0) return KOVA_NO_TIMER;
    }
    return atomic_load(&s_pwait2_state) > 0 ? KOVA_NANOSECOND_WAIT : KOVA_MILLISECOND_WAIT;
#elif defined(__APPLE__) || defined(__FreeBSD__)
    return KOVA_NANOSECOND_WAIT;
#elif defined(__linux__) || defined(_WIN32)
    return KOVA_MILLISECOND_WAIT;
#else
    return KOVA_NO_TIMER;
#endif
}

size_t kova_pal_io_page_size(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    return info.dwPageSize;
#else
    long size = sysconf(_SC_PAGESIZE);
    return size > 0 ? (size_t)size : 0;
#endif
}

enum { LINEAR_IO_CAPACITY = 64 };

#if !defined(_WIN32)
static keel_io_err_t linear_io_errno(int error) {
    switch (error) {
    case 0: return KEEL_IO_OK;
    case ECANCELED: return KEEL_IO_CANCELED;
    case EBADF: return KEEL_IO_CLOSED;
    case EACCES:
    case EPERM: return KEEL_IO_PERMISSION_DENIED;
    case EROFS: return KEEL_IO_READ_ONLY;
    case EAGAIN: return KEEL_IO_WOULD_BLOCK;
    default: return KEEL_IO_OTHER;
    }
}

typedef struct {
    int fd;
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
    struct aiocb aio;
#endif
} pal_file;

bool kova_pal_file_open(void* backend, void* request, intptr_t fd, bool write_op) {
    (void)backend;
    if (fd < 0 || fd > INT_MAX) return false;
    int file = fcntl((int)fd, F_DUPFD_CLOEXEC, 0);
    if (file < 0) return false;
    struct stat info;
    int flags = fcntl(file, F_GETFL);
    if (flags >= 0 && fstat(file, &info) == 0 && S_ISREG(info.st_mode) &&
        (write_op ? ((flags & O_ACCMODE) != O_RDONLY && !(flags & O_APPEND))
                  : (flags & O_ACCMODE) != O_WRONLY)) {
        ((pal_file*)request)->fd = file;
        return true;
    }
    close(file);
    return false;
}

void kova_pal_file_close(void* request) { close(((pal_file*)request)->fd); }

int32_t kova_pal_file_transfer(void* request, uintptr_t data, uint32_t size,
                               uint64_t offset, bool write_op, size_t* count) {
    int fd = ((pal_file*)request)->fd;
    ssize_t rc;
    do {
        rc = write_op ? pwrite(fd, (void*)data, size, (off_t)offset)
                      : pread(fd, (void*)data, size, (off_t)offset);
    } while (rc < 0 && errno == EINTR);
    *count = rc < 0 ? 0 : (size_t)rc;
    return rc < 0 ? linear_io_errno(errno) : KEEL_IO_OK;
}
#endif

#if defined(__linux__)
typedef struct {
    int fd;
    void* sq_map;
    void* cq_map;
    size_t sq_size;
    size_t cq_size;
    size_t sqes_size;
    _Atomic unsigned* sq_head;
    _Atomic unsigned* sq_tail;
    _Atomic unsigned* cq_head;
    _Atomic unsigned* cq_tail;
    unsigned sq_mask;
    unsigned cq_mask;
    unsigned* sq_array;
    struct io_uring_sqe* sqes;
    struct io_uring_cqe* cqes;
} linear_uring_t;
static void linear_uring_destroy(linear_uring_t* ring) {
    close(ring->fd);
    if (ring->sqes) munmap(ring->sqes, ring->sqes_size);
    if (ring->cq_map && ring->cq_map != ring->sq_map) munmap(ring->cq_map, ring->cq_size);
    if (ring->sq_map) munmap(ring->sq_map, ring->sq_size);
    *ring = (linear_uring_t){.fd = -1};
}

static bool linear_uring_probe(int fd) {
    enum { probe_ops = 128 };
    struct io_uring_probe* probe = calloc(1, sizeof(*probe) + probe_ops * sizeof(probe->ops[0]));
    if (!probe) return false;
    bool read_ok = false, write_ok = false, cancel_ok = false;
    if (syscall(SYS_io_uring_register, fd, IORING_REGISTER_PROBE, probe, probe_ops) == 0) {
        for (unsigned i = 0; i < probe->ops_len; ++i) {
            if (!(probe->ops[i].flags & IO_URING_OP_SUPPORTED)) continue;
            if (probe->ops[i].op == IORING_OP_READ) read_ok = true;
            if (probe->ops[i].op == IORING_OP_WRITE) write_ok = true;
            if (probe->ops[i].op == IORING_OP_ASYNC_CANCEL) cancel_ok = true;
        }
    }
    free(probe);
    return read_ok && write_ok && cancel_ok;
}

static void* linear_uring_map(int fd, size_t size, off_t offset) {
    void* ptr = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, offset);
    return ptr == MAP_FAILED ? NULL : ptr;
}

static bool linear_uring_init(linear_uring_t* ring) {
    struct io_uring_params params = {0};
    ring->fd = (int)syscall(SYS_io_uring_setup, LINEAR_IO_CAPACITY * 2, &params);
    if (ring->fd < 0) return false;
    /* Each table slot holds at most one original CQE. Cancel acknowledgments
     * have a separate quota, even after the original has been retired. */
    if (!(params.features & IORING_FEAT_NODROP) ||
        params.cq_entries < 2 * LINEAR_IO_CAPACITY || !linear_uring_probe(ring->fd) ||
        syscall(SYS_io_uring_enter, ring->fd, 0u, 0u, 0u, NULL, 0u) < 0) goto fail;

    ring->sq_size = params.sq_off.array + params.sq_entries * sizeof(unsigned);
    ring->cq_size = params.cq_off.cqes + params.cq_entries * sizeof(struct io_uring_cqe);
    bool single_map = (params.features & IORING_FEAT_SINGLE_MMAP) != 0;
    if (single_map && ring->sq_size < ring->cq_size) ring->sq_size = ring->cq_size;
    ring->sq_map = linear_uring_map(ring->fd, ring->sq_size, IORING_OFF_SQ_RING);
    ring->cq_map = single_map ? ring->sq_map : linear_uring_map(ring->fd, ring->cq_size, IORING_OFF_CQ_RING);
    ring->sqes_size = params.sq_entries * sizeof(struct io_uring_sqe);
    ring->sqes = linear_uring_map(ring->fd, ring->sqes_size, IORING_OFF_SQES);
    if (!ring->sq_map || !ring->cq_map || !ring->sqes) goto fail;
    char* sq = ring->sq_map;
    char* cq = ring->cq_map;
    ring->sq_head = (_Atomic unsigned*)(sq + params.sq_off.head);
    ring->sq_tail = (_Atomic unsigned*)(sq + params.sq_off.tail);
    ring->sq_mask = *(const unsigned*)(sq + params.sq_off.ring_mask);
    ring->sq_array = (unsigned*)(sq + params.sq_off.array);
    ring->cq_head = (_Atomic unsigned*)(cq + params.cq_off.head);
    ring->cq_tail = (_Atomic unsigned*)(cq + params.cq_off.tail);
    ring->cq_mask = *(const unsigned*)(cq + params.cq_off.ring_mask);
    ring->cqes = (struct io_uring_cqe*)(cq + params.cq_off.cqes);
    return true;
fail:
    linear_uring_destroy(ring);
    return false;
}

typedef struct {
    intptr_t handles[3];
    linear_uring_t ring;
} pal_linear;

/* submit, cancel and pop all run under the IoLoop gate. This ring has
 * no SQPOLL thread, so only the driver's enter can consume a published SQE.
 * Wake once per empty -> nonempty transition, including a lone cancel. */
static bool linear_uring_queue(pal_linear* backend, struct io_uring_sqe sqe) {
    linear_uring_t* ring = &backend->ring;
    unsigned tail = atomic_load_explicit(ring->sq_tail, memory_order_relaxed);
    unsigned head = atomic_load_explicit(ring->sq_head, memory_order_acquire);
    if (tail - head > ring->sq_mask) return false;
    if (tail == head && !kova_pal_poll_signal(backend->handles)) return false;
    unsigned index = tail & ring->sq_mask;
    ring->sqes[index] = sqe;
    ring->sq_array[index] = index;
    atomic_store_explicit(ring->sq_tail, tail + 1, memory_order_release);
    return true;
}

static bool linear_uring_flush(linear_uring_t* ring, kova_pal_io_cqe* failure) {
    enum { batch = 16 };
    unsigned tail = atomic_load_explicit(ring->sq_tail, memory_order_relaxed);
    unsigned head = atomic_load_explicit(ring->sq_head, memory_order_acquire);
    while (head != tail) {
        unsigned count = tail - head;
        long rc = syscall(SYS_io_uring_enter, ring->fd, count < batch ? count : batch,
                          0u, 0u, NULL, 0u);
        int error = rc < 0 ? errno : EIO;
        unsigned consumed = atomic_load_explicit(ring->sq_head, memory_order_acquire);
        if (consumed != head || error == EINTR) {
            head = consumed;
            continue;
        }
        /* The kernel made no progress. Fail the first unconsumed SQE,
         * never a later cancel or a request outside this enter. With no
         * SQPOLL and the gate held we can compact the unconsumed suffix
         * in place. Keep the identity sq_array mapping across wraparound. */
        const struct io_uring_sqe* first = &ring->sqes[head & ring->sq_mask];
        bool cancel = first->opcode == IORING_OP_ASYNC_CANCEL;
        uint64_t id = cancel ? first->addr : first->user_data;
        for (unsigned i = head; i + 1 != tail; ++i)
            ring->sqes[i & ring->sq_mask] = ring->sqes[(i + 1) & ring->sq_mask];
        atomic_store_explicit(ring->sq_tail, tail - 1, memory_order_release);
        *failure = (kova_pal_io_cqe){id, 0, 0, linear_io_errno(error), cancel};
        return false;
    }
    return true;
}

void* kova_pal_linear_open(int32_t* kind, bool prefer_uring) {
    pal_linear* backend = calloc(1, sizeof(*backend));
    if (!backend) return NULL;
    backend->ring.fd = -1;
    if (!kova_pal_poll_open(backend->handles)) {
        free(backend);
        return NULL;
    }
    *kind = KEEL_IO_BACKEND_EPOLL;
    if (prefer_uring && linear_uring_init(&backend->ring)) {
        struct epoll_event event = {.events = EPOLLIN, .data.u64 = 1};
        if (epoll_ctl((int)backend->handles[0], EPOLL_CTL_ADD, backend->ring.fd, &event) == 0) {
            *kind = KEEL_IO_BACKEND_IO_URING;
        } else {
            linear_uring_destroy(&backend->ring);
        }
    }
    return backend;
}

void kova_pal_linear_close(void* handle) {
    pal_linear* backend = handle;
    if (backend->ring.fd >= 0) linear_uring_destroy(&backend->ring);
    kova_pal_poll_close(backend->handles);
    free(backend);
}

bool kova_pal_linear_signal(void* handle) { return kova_pal_poll_signal(((pal_linear*)handle)->handles); }

int32_t kova_pal_linear_wait(void* handle, kova_pal_io_cqe* cqes, bool retry) {
    (void)cqes;
    pal_linear* backend = handle;
    struct epoll_event events[2];
    int n = epoll_wait((int)backend->handles[0], events, 2, retry ? 10 : -1);
    if (n < 0 && errno != EINTR) return -1;
    uint64_t counter;
    while (read((int)backend->handles[1], &counter, sizeof(counter)) < 0 && errno == EINTR) {}
    return 0;
}

bool kova_pal_uring_pop(void* handle, kova_pal_io_cqe* out) {
    linear_uring_t* ring = &((pal_linear*)handle)->ring;
    if (!linear_uring_flush(ring, out)) return true;
    unsigned head = atomic_load_explicit(ring->cq_head, memory_order_relaxed);
    unsigned tail = atomic_load_explicit(ring->cq_tail, memory_order_acquire);
    if (head == tail) return false;
    struct io_uring_cqe cqe = ring->cqes[head & ring->cq_mask];
    atomic_store_explicit(ring->cq_head, head + 1, memory_order_release);
    *out = (kova_pal_io_cqe){cqe.user_data, 0, cqe.res < 0 ? 0 : (size_t)cqe.res,
                            cqe.res < 0 ? linear_io_errno(-cqe.res) : KEEL_IO_OK, false};
    return true;
}

int32_t kova_pal_file_submit(void* handle, void* request, uintptr_t data, uint32_t size,
                             uint64_t offset, uint64_t id, bool write_op) {
    linear_uring_t* ring = &((pal_linear*)handle)->ring;
    if (ring->fd < 0) return 1;
    struct io_uring_sqe sqe = {
        .opcode = write_op ? IORING_OP_WRITE : IORING_OP_READ, .flags = IOSQE_ASYNC,
        .fd = ((pal_file*)request)->fd, .off = offset, .addr = data, .len = size, .user_data = id,
    };
    return linear_uring_queue(handle, sqe) ? 0 : -1;
}

bool kova_pal_file_cancel(void* handle, void* request, uint64_t id) {
    (void)request;
    struct io_uring_sqe sqe = {.opcode = IORING_OP_ASYNC_CANCEL, .fd = -1, .addr = id};
    return linear_uring_queue(handle, sqe);
}

#elif defined(_WIN32)
static keel_io_err_t linear_win_error(DWORD error) {
    switch (error) {
    case ERROR_SUCCESS: return KEEL_IO_OK;
    case ERROR_HANDLE_EOF: return KEEL_IO_EOF;
    case ERROR_OPERATION_ABORTED: return KEEL_IO_CANCELED;
    case ERROR_INVALID_HANDLE: return KEEL_IO_CLOSED;
    case ERROR_ACCESS_DENIED: return KEEL_IO_PERMISSION_DENIED;
    case ERROR_WRITE_PROTECT: return KEEL_IO_READ_ONLY;
    default: return KEEL_IO_OTHER;
    }
}

typedef NTSTATUS (NTAPI *query_object_fn)(HANDLE, OBJECT_INFORMATION_CLASS, PVOID, ULONG, PULONG);
typedef struct { HANDLE port; query_object_fn query; } pal_linear;
typedef struct { OVERLAPPED overlapped; HANDLE file; } pal_file;

void* kova_pal_linear_open(int32_t* kind, bool prefer_uring) {
    (void)prefer_uring;
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    FARPROC symbol = ntdll ? GetProcAddress(ntdll, "NtQueryObject") : NULL;
    if (!symbol) return NULL;
    pal_linear* backend = malloc(sizeof(*backend));
    if (!backend) return NULL;
    memcpy(&backend->query, &symbol, sizeof(symbol));
    backend->port = CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1);
    if (!backend->port) { free(backend); return NULL; }
    *kind = KEEL_IO_BACKEND_IOCP;
    return backend;
}

void kova_pal_linear_close(void* handle) {
    CloseHandle(((pal_linear*)handle)->port);
    free(handle);
}

bool kova_pal_file_open(void* handle, void* request, intptr_t fd, bool write_op) {
    HANDLE file = (HANDLE)fd, stable, process = GetCurrentProcess();
    if (!file || file == INVALID_HANDLE_VALUE ||
        !DuplicateHandle(process, file, process, &stable, 0, FALSE, DUPLICATE_SAME_ACCESS)) return false;
    ACCESS_MASK access = write_op ? FILE_WRITE_DATA : FILE_READ_DATA;
    PUBLIC_OBJECT_BASIC_INFORMATION object;
    FILE_STANDARD_INFO standard;
    HANDLE reopened = INVALID_HANDLE_VALUE;
    if (GetFileType(stable) == FILE_TYPE_DISK &&
        ((pal_linear*)handle)->query(stable, ObjectBasicInformation, &object, sizeof(object), NULL) == 0 &&
        (object.GrantedAccess & access) == access &&
        GetFileInformationByHandleEx(stable, FileStandardInfo, &standard, sizeof(standard)) &&
        !standard.Directory) {
        reopened = ReOpenFile(stable, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              FILE_FLAG_OVERLAPPED);
    }
    CloseHandle(stable);
    if (reopened == INVALID_HANDLE_VALUE) return false;
    ((pal_file*)request)->file = reopened;
    return true;
}

void kova_pal_file_close(void* handle) { CloseHandle(((pal_file*)handle)->file); }

int32_t kova_pal_file_submit(void* handle, void* request, uintptr_t data, uint32_t size,
                             uint64_t offset, uint64_t id, bool write_op) {
    pal_file* file = request;
    ULONG_PTR ticket = (ULONG_PTR)id;
    if ((uint64_t)ticket != id ||
        !CreateIoCompletionPort(file->file, ((pal_linear*)handle)->port, ticket, 0)) return -1;
    file->overlapped.Offset = (DWORD)offset;
    file->overlapped.OffsetHigh = (DWORD)(offset >> 32);
    DWORD unused;
    BOOL ok = write_op ? WriteFile(file->file, (void*)data, size, &unused, &file->overlapped)
                       : ReadFile(file->file, (void*)data, size, &unused, &file->overlapped);
    if (!ok) {
        DWORD error = GetLastError();
        if (error != ERROR_IO_PENDING) return 2 + linear_win_error(error);
    }
    return 0;
}

bool kova_pal_file_cancel(void* handle, void* request, uint64_t id) {
    (void)handle; (void)id;
    pal_file* file = request;
    (void)CancelIoEx(file->file, &file->overlapped);
    return true;
}

bool kova_pal_linear_signal(void* handle) {
    return PostQueuedCompletionStatus(((pal_linear*)handle)->port, 0, 0, NULL) != 0;
}

int32_t kova_pal_linear_wait(void* handle, kova_pal_io_cqe* cqe, bool retry) {
    (void)retry;
    /* runtime/io/linear.kova supplies [16]Cqe. Wake packets can share
     * a harvest with file completions and have no OVERLAPPED. */
    OVERLAPPED_ENTRY entries[16];
    ULONG ready = 0;
    if (!GetQueuedCompletionStatusEx(((pal_linear*)handle)->port, entries, 16,
                                     &ready, INFINITE, FALSE)) return -1;
    int32_t n = 0;
    for (ULONG i = 0; i < ready; ++i) {
        OVERLAPPED* op = entries[i].lpOverlapped;
        if (!op) continue;
        DWORD error = ERROR_SUCCESS;
        if ((NTSTATUS)entries[i].Internal < 0) {
            /* Translate this packet's status, not the wait's last error.
             * OVERLAPPED is the first field and the file is still pinned. */
            DWORD ignored;
            if (!GetOverlappedResult(((pal_file*)op)->file, op, &ignored, FALSE))
                error = GetLastError();
        }
        cqe[n++] = (kova_pal_io_cqe){entries[i].lpCompletionKey, (uintptr_t)op,
                                     entries[i].dwNumberOfBytesTransferred, linear_win_error(error), false};
    }
    return n;
}

int32_t kova_pal_file_transfer(void* req, uintptr_t data, uint32_t size,
                               uint64_t offset, bool write_op, size_t* count) {
    (void)req; (void)data; (void)size; (void)offset; (void)write_op; (void)count;
    return KEEL_IO_OTHER;
}
#else

typedef struct { int fd; } pal_linear;

static bool linear_control(int fd, uint16_t flags, uint32_t fflags) {
    int rc;
#if defined(__APPLE__)
    struct kevent64_s event = {.filter = EVFILT_USER, .flags = flags, .fflags = fflags};
    do { rc = kevent64(fd, &event, 1, NULL, 0, 0, NULL); } while (rc < 0 && errno == EINTR);
#else
    struct kevent event;
    EV_SET(&event, 0, EVFILT_USER, flags, fflags, 0, NULL);
    do { rc = kevent(fd, &event, 1, NULL, 0, NULL); } while (rc < 0 && errno == EINTR);
#endif
    return rc == 0;
}

void* kova_pal_linear_open(int32_t* kind, bool prefer_uring) {
    (void)prefer_uring;
#if defined(__APPLE__) || defined(__FreeBSD__)
    pal_linear* backend = malloc(sizeof(*backend));
    if (!backend) return NULL;
    backend->fd = kqueue();
    if (backend->fd == 0) {
        int fd = fcntl(0, F_DUPFD_CLOEXEC, 1);
        close(0);
        backend->fd = fd;
    }
    if (backend->fd < 0 || !linear_control(backend->fd, EV_ADD | EV_CLEAR, 0)) {
        if (backend->fd >= 0) close(backend->fd);
        free(backend);
        return NULL;
    }
    (void)fcntl(backend->fd, F_SETFD, FD_CLOEXEC);
    *kind = KEEL_IO_BACKEND_KQUEUE;
    return backend;
#else
    (void)kind;
    return NULL;
#endif
}

void kova_pal_linear_close(void* handle) {
    close(((pal_linear*)handle)->fd);
    free(handle);
}

bool kova_pal_linear_signal(void* handle) { return linear_control(((pal_linear*)handle)->fd, 0, NOTE_TRIGGER); }

int32_t kova_pal_file_submit(void* handle, void* request, uintptr_t data, uint32_t size,
                             uint64_t offset, uint64_t id, bool write_op) {
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
    pal_file* file = request;
    file->aio.aio_fildes = file->fd;
    file->aio.aio_offset = (off_t)offset;
    file->aio.aio_buf = (void*)data;
    file->aio.aio_nbytes = size;
    file->aio.aio_sigevent.sigev_notify = SIGEV_KEVENT;
    file->aio.aio_sigevent.sigev_signo = ((pal_linear*)handle)->fd;
    file->aio.aio_sigevent.sigev_value.sival_ptr = (void*)(uintptr_t)id;
    if ((write_op ? aio_write(&file->aio) : aio_read(&file->aio)) == 0) return 0;
    if (errno != EINVAL && errno != EAGAIN && errno != ENOSYS && errno != EOPNOTSUPP) return -1;
#else
    (void)handle; (void)request; (void)data; (void)size; (void)offset; (void)id; (void)write_op;
#endif
    return 1;
}

bool kova_pal_file_cancel(void* handle, void* request, uint64_t id) {
    // Canceling Darwin's AIO queue can suppress the original EVFILT_AIO.
    (void)handle; (void)request; (void)id;
    return true;
}

int32_t kova_pal_linear_wait(void* handle, kova_pal_io_cqe* cqes, bool retry) {
    (void)retry;
    int fd = ((pal_linear*)handle)->fd;
#if defined(__APPLE__)
    struct kevent64_s events[16];
    int ready = kevent64(fd, NULL, 0, events, 16, 0, NULL);
#else
    struct kevent events[16];
    int ready = kevent(fd, NULL, 0, events, 16, NULL);
#endif
    if (ready < 0) return errno == EINTR ? 0 : -1;
    int n = 0;
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
    for (int i = 0; i < ready; ++i) {
        if (events[i].filter != EVFILT_AIO) continue;
        int64_t count = (int64_t)events[i].ext[1];
        cqes[n++] = (kova_pal_io_cqe){events[i].udata, 0, count < 0 ? 0 : (size_t)count,
                                    linear_io_errno((int)events[i].ext[0]), false};
    }
#else
    (void)cqes;
#endif
    return n;
}
#endif

#if !defined(__linux__)
bool kova_pal_uring_pop(void* handle, kova_pal_io_cqe* out) { (void)handle; (void)out; return false; }
#endif

_Static_assert(_Alignof(pal_file) <= 16, "I/O request storage alignment");
size_t kova_pal_file_size(void) { return sizeof(pal_file); }

typedef struct {
    keel_cpu_entry_fn_t entry;
    int64_t arg;
    keel_domain_t* domain;
    void* arena;
    uintptr_t mem_ledger;
    keel_attenuation_cap_t cap;
} cpu_call_t;

static int64_t run_cpu_call(void* arg) {
    const cpu_call_t* call = arg;
    keel_context_frame_t** slot = keel_current_frame_slot();
    keel_context_frame_t* previous = *slot;
    keel_context_frame_t frame = {.domain = call->domain, .mem_ledger = call->mem_ledger};
    *slot = &frame;
    keel_mem_push(call->arena);
    keel_cap_scope_t cap;
    keel_cap_scope_push(&cap, call->cap);
    const int64_t result = call->entry(call->arg);
    keel_cap_scope_pop(&cap);
    keel_mem_pop();
    *slot = previous;
    return result;
}

keel_io_err_t kova_vthread_cpu_run(keel_offload_pool_t* pool, keel_cpu_entry_fn_t entry, int64_t arg) {
    /* The caller lends its arena and ledger until the callback finishes. */
    const keel_context_frame_t* caller = keel_current_frame();
    cpu_call_t call = {
        .entry = entry, .arg = arg, .domain = caller->domain,
        .arena = keel_mem_current(), .mem_ledger = caller->mem_ledger, .cap = keel_cap_snapshot(),
    };
    return keel_offload_pool_run(pool, run_cpu_call, &call, NULL, NULL);
}

int64_t keel_io_reactor_create(void) { return (int64_t)(intptr_t)keel_reactor_create(); }

int64_t keel_io_reactor_sleep_ns(int64_t reactor, int64_t ns) {
    if (ns < 0) return KEEL_IO_OTHER;
    if (keel_task_is_canceled()) return KEEL_IO_CANCELED;
    return keel_reactor_sleep_ns((keel_reactor_t*)(intptr_t)reactor, (uint64_t)ns, keel_cancel_current());
}

void keel_io_reactor_destroy(int64_t reactor) { keel_reactor_destroy((keel_reactor_t*)(intptr_t)reactor); }

int64_t keel_io_offload_create(int64_t workers, int64_t capacity) {
    if (workers < 0 || capacity < 0 || (uint64_t)workers > SIZE_MAX || (uint64_t)capacity > SIZE_MAX) return 0;
    return (int64_t)(intptr_t)keel_offload_pool_create((size_t)workers, (size_t)capacity);
}

void keel_io_offload_destroy(int64_t pool) { keel_offload_pool_destroy((keel_offload_pool_t*)(intptr_t)pool); }

#if !defined(_WIN32)
static ssize_t stdio_write(int fd, const void* data, size_t size) {
    struct sigaction sa;
    if (sigaction(SIGPIPE, NULL, &sa) == 0 &&
        (sa.sa_flags & SA_SIGINFO) == 0 &&
        sa.sa_handler == SIG_IGN) {
        return write(fd, data, size);
    }
    sigset_t blocked, previous, pending;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGPIPE);
    int error = pthread_sigmask(SIG_BLOCK, &blocked, &previous);
    if (error) { errno = error; return -1; }

    ssize_t count = -1;
    if (sigpending(&pending) == 0) {
        bool already_pending = sigismember(&pending, SIGPIPE) == 1;
        count = write(fd, data, size);
        // Consume only a new SIGPIPE. Ignored signals may never become pending.
        if (count < 0 && errno == EPIPE && !already_pending) {
#if defined(__APPLE__)
            int signo;
            if (sigpending(&pending) == 0 && sigismember(&pending, SIGPIPE) == 1)
                while (sigwait(&blocked, &signo) == EINTR) {}
#else
            const struct timespec now = {0};
            while (sigtimedwait(&blocked, NULL, &now) < 0 && errno == EINTR) {}
#endif
            errno = EPIPE;
        }
    }
    int saved = errno;
    pthread_sigmask(SIG_SETMASK, &previous, NULL);
    errno = saved;
    return count;
}
#endif

int64_t keel_stdio_transfer(int32_t stream, uintptr_t address, int64_t length) {
    if (stream < 0 || stream > 2 || length < 0) return -1;
    if (!length) return 0;
    size_t size = length > INT_MAX ? INT_MAX : (size_t)length;
#if defined(_WIN32)
    HANDLE handle = GetStdHandle(stream == 0 ? STD_INPUT_HANDLE :
                                 stream == 1 ? STD_OUTPUT_HANDLE : STD_ERROR_HANDLE);
    DWORD count = 0;
    if (stream == 0) {
        if (!ReadFile(handle, (void*)address, (DWORD)size, &count, NULL))
            return GetLastError() == ERROR_BROKEN_PIPE ? 0 : -1;
    } else if (!WriteFile(handle, (const void*)address, (DWORD)size, &count, NULL)) {
        return -1;
    }
    return count;
#else
    ssize_t count;
    do {
        count = stream == 0 ? read(stream, (void*)address, size)
                            : stdio_write(stream, (const void*)address, size);
    } while (count < 0 && errno == EINTR);
    return count;
#endif
}
