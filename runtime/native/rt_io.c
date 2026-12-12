#if !defined(_WIN32) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if defined(_WIN32)
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <winternl.h>
#include <io.h>
#endif

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_net_public.h"
#include "rt_socket_internal.h"
#include "rt_stackless_internal.h"
#if !defined(_WIN32)
#include <arpa/inet.h>
#include <netinet/tcp.h>
#include <sys/ioctl.h>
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
#define KEEL_REACTOR_KQUEUE 1
#include <unistd.h>
#endif

/* The service gate protects the user count and the single destroyer's waker.
 * The owning caller must serialize destruction with other destroy calls. */
static void io_wait_for_users(keel_os_mutex_t* gate, const size_t* users,
                              keel_carrier_waker_t* drain_waker) {
    while (*users) {
        keel_carrier_waker_t waker = keel_coro_arm_waker();
        if (!waker.target) abort();
        *drain_waker = waker;
        keel_os_mutex_unlock(gate);
        keel_coro_park_with_waker(waker, 0);
        keel_coro_disarm_waker(waker);
        keel_os_mutex_lock(gate);
        *drain_waker = (keel_carrier_waker_t){0};
        keel_waker_release(waker);
    }
}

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
#include <sys/syscall.h>
#ifndef SYS_epoll_pwait2
#if defined(__x86_64__) || defined(__aarch64__)
#define SYS_epoll_pwait2 441
#endif
#endif

int keel_pal_epoll_wait_tiered(int epfd, struct epoll_event* events, int maxevents, uint64_t ns) {
#if defined(SYS_epoll_pwait2)
    static _Atomic int s_pwait2_state = 0; /* 0=probe, 1=supported, -1=fallback_ms */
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

#if defined(__linux__)
static void signal_eventfd(int fd) {
    uint64_t one = 1;
    while (write(fd, &one, sizeof(one)) < 0 && errno == EINTR) {}
}

static void drain_eventfd(int fd) {
    uint64_t counter;
    while (read(fd, &counter, sizeof(counter)) < 0 && errno == EINTR) {}
}
#elif !defined(_WIN32) && !defined(__APPLE__)
static int kqueue_change(int fd, struct kevent* ev) {
    int rc;
    do {
        rc = kevent(fd, ev, 1, NULL, 0, NULL);
    } while (rc < 0 && errno == EINTR);
    return rc;
}
#endif

typedef struct offload_job offload_job_t;
typedef struct {
    offload_job_t* head;
    offload_job_t* tail;
    size_t count;
} offload_queue_t;

typedef enum {
    OFFLOAD_NEW,
    OFFLOAD_QUEUED,
    OFFLOAD_RUNNING,
    OFFLOAD_DONE,
} offload_phase_t;

struct offload_job {
    keel_offload_pool_t* pool;
    offload_job_t* prev;
    offload_job_t* next;
    offload_queue_t* queue;
    keel_blocking_fn_t fn;
    void* arg;
    keel_carrier_waker_t waker;
    uint64_t deadline_ns;
    offload_phase_t phase;
    bool canceled;
    keel_io_err_t status;
    int64_t result;
};

struct keel_offload_pool {
    keel_os_mutex_t gate;
    keel_os_cond_t available;
    keel_carrier_waker_t drain_waker;
    keel_os_thread_t* workers;
    size_t worker_count;
    size_t capacity;
    size_t users;
    bool stopping;
    offload_queue_t queue;
    offload_queue_t admission;
};

static KEEL_THREAD_LOCAL keel_offload_pool_t* active_offload_pool;

static void offload_push(offload_queue_t* queue, offload_job_t* job) {
    job->queue = queue;
    job->prev = queue->tail;
    job->next = NULL;
    if (queue->tail) queue->tail->next = job;
    else queue->head = job;
    queue->tail = job;
    ++queue->count;
}

static void offload_remove(offload_job_t* job) {
    offload_queue_t* queue = job->queue;
    if (job->prev) job->prev->next = job->next;
    else queue->head = job->next;
    if (job->next) job->next->prev = job->prev;
    else queue->tail = job->prev;
    --queue->count;
    job->queue = NULL;
}

static void offload_promote(keel_offload_pool_t* pool) {
    if (pool->admission.head && pool->queue.count < pool->capacity) {
        offload_job_t* job = pool->admission.head;
        offload_remove(job);
        offload_push(&pool->queue, job);
        keel_os_cond_signal(&pool->available);
    }
}

static keel_carrier_waker_t offload_complete(offload_job_t* job, keel_io_err_t status,
                                            int64_t result) {
    job->phase = OFFLOAD_DONE;
    job->status = status;
    job->result = result;
    keel_waker_retain(job->waker);
    return job->waker;
}

static void offload_notify(keel_carrier_waker_t waker) {
    keel_waker_wake(waker);
    keel_waker_release(waker);
}

static bool offload_expired(uint64_t deadline_ns) {
    return deadline_ns && deadline_ns <= keel_monotonic_now_ns();
}

static void offload_cancel(void* arg) {
    offload_job_t* job = arg;
    keel_offload_pool_t* pool = job->pool;
    keel_carrier_waker_t waker = {0};
    keel_os_mutex_lock(&pool->gate);
    job->canceled = true;
    if (job->phase == OFFLOAD_QUEUED) {
        offload_remove(job);
        offload_promote(pool);
        waker = offload_complete(job, KEEL_IO_CANCELED, 0);
    }
    keel_os_mutex_unlock(&pool->gate);
    offload_notify(waker);
}

static void offload_worker(void* arg) {
    keel_offload_pool_t* pool = arg;
    active_offload_pool = pool;
    keel_os_mutex_lock(&pool->gate);
    for (;;) {
        while (!pool->queue.head && !pool->stopping)
            keel_os_cond_wait(&pool->available, &pool->gate, 0);
        offload_job_t* job = pool->queue.head;
        if (!job) break;
        offload_remove(job);
        offload_promote(pool);
        int64_t result = 0;
        keel_io_err_t status = KEEL_IO_WOULD_BLOCK;
        if (!offload_expired(job->deadline_ns)) {
            job->phase = OFFLOAD_RUNNING;
            keel_os_mutex_unlock(&pool->gate);
            result = job->fn(job->arg);
            keel_os_mutex_lock(&pool->gate);
            if (job->canceled) status = KEEL_IO_CANCELED;
            else if (!offload_expired(job->deadline_ns)) status = KEEL_IO_OK;
        }
        keel_carrier_waker_t waker = offload_complete(job, status, result);
        keel_os_mutex_unlock(&pool->gate);
        offload_notify(waker);
        keel_os_mutex_lock(&pool->gate);
    }
    keel_os_mutex_unlock(&pool->gate);
    active_offload_pool = NULL;
}

keel_offload_pool_t* keel_offload_pool_create(size_t workers, size_t capacity) {
    if (!workers || !capacity || workers > SIZE_MAX / sizeof(keel_os_thread_t)) return NULL;
    keel_offload_pool_t* pool = calloc(1, sizeof(*pool));
    if (!pool) return NULL;
    pool->capacity = capacity;
    pool->workers = calloc(workers, sizeof(*pool->workers));
    if (!pool->workers) goto free_pool;
    if (!keel_os_mutex_init(&pool->gate)) goto free_workers;
    if (!keel_os_cond_init(&pool->available)) goto destroy_gate;
    for (; pool->worker_count < workers; ++pool->worker_count) {
        if (!keel_os_thread_start(&pool->workers[pool->worker_count], offload_worker, pool)) {
            keel_offload_pool_destroy(pool);
            return NULL;
        }
    }
    return pool;

destroy_gate:
    keel_os_mutex_destroy(&pool->gate);
free_workers:
    free(pool->workers);
free_pool:
    free(pool);
    return NULL;
}

void keel_offload_pool_destroy(keel_offload_pool_t* pool) {
    if (!pool) return;
    keel_os_mutex_lock(&pool->gate);
    pool->stopping = true;
    keel_os_cond_broadcast(&pool->available);
    io_wait_for_users(&pool->gate, &pool->users, &pool->drain_waker);
    keel_os_mutex_unlock(&pool->gate);
    for (size_t i = 0; i < pool->worker_count; ++i) keel_os_thread_join(pool->workers[i]);
    keel_os_cond_destroy(&pool->available);
    keel_os_mutex_destroy(&pool->gate);
    free(pool->workers);
    free(pool);
}

static keel_io_err_t offload_run(keel_offload_pool_t* pool, keel_blocking_fn_t fn, void* arg,
                                 keel_cancel_state_t* cancel, int64_t* out_res, bool wait_admission) {
    if (!pool || !fn) return KEEL_IO_OTHER;
    if (active_offload_pool == pool) return KEEL_IO_WOULD_BLOCK;

    uint64_t deadline_ns = cancel && cancel->deadline_ns > 0 ? (uint64_t)cancel->deadline_ns : 0;
    if (offload_expired(deadline_ns)) return KEEL_IO_WOULD_BLOCK;
    /* `job` and the caller's `arg` live on this coroutine's stack. A foreign
     * offload worker may retain pointers into either until completion, so keep
     * the stack mapped in place for the whole publication window. */
    bool pin = keel_carrier_may_freeze();
    if (pin) keel_coro_pin_freeze();
    offload_job_t job = {
        .pool = pool, .fn = fn, .arg = arg, .deadline_ns = deadline_ns, .status = KEEL_IO_OTHER
    };
    job.waker = keel_coro_arm_waker();
    if (!job.waker.target) {
        if (pin) keel_coro_unpin_freeze();
        return KEEL_IO_OTHER;
    }

    keel_os_mutex_lock(&pool->gate);
    ++pool->users;
    keel_os_mutex_unlock(&pool->gate);
    keel_cancel_subscription_t* subscription = keel_cancel_subscribe(cancel, offload_cancel, &job);

    keel_os_mutex_lock(&pool->gate);
    bool queued = false;
    if (job.canceled) {
        job.status = KEEL_IO_CANCELED;
    } else if (pool->stopping) {
        job.status = KEEL_IO_CLOSED;
    } else if (offload_expired(job.deadline_ns)) {
        job.status = KEEL_IO_WOULD_BLOCK;
    } else if (pool->queue.count < pool->capacity) {
        job.phase = OFFLOAD_QUEUED;
        offload_push(&pool->queue, &job);
        keel_os_cond_signal(&pool->available);
        queued = true;
    } else if (wait_admission) {
        job.phase = OFFLOAD_QUEUED;
        offload_push(&pool->admission, &job);
        queued = true;
    } else {
        job.status = KEEL_IO_WOULD_BLOCK;
    }
    keel_os_mutex_unlock(&pool->gate);

    if (queued && !keel_coro_park_with_waker(job.waker, job.deadline_ns)) {
        keel_os_mutex_lock(&pool->gate);
        if (job.phase == OFFLOAD_QUEUED) {
            offload_remove(&job);
            offload_promote(pool);
            job.phase = OFFLOAD_DONE;
            job.status = KEEL_IO_WOULD_BLOCK;
        } else if (job.phase == OFFLOAD_RUNNING) {
            /* The worker may still be using the caller's argument. Switch to
             * an untimed wait for completion before unwinding its stack. */
            keel_coro_disarm_waker(job.waker);
            keel_waker_release(job.waker);
            job.waker = keel_coro_arm_waker();
            if (!job.waker.target) abort();
            keel_os_mutex_unlock(&pool->gate);
            keel_coro_park_with_waker(job.waker, 0);
            keel_os_mutex_lock(&pool->gate);
        }
        keel_os_mutex_unlock(&pool->gate);
    }
    keel_coro_disarm_waker(job.waker);
    keel_waker_release(job.waker);
    keel_cancel_unsubscribe(subscription);
    keel_os_mutex_lock(&pool->gate);
    if (--pool->users == 0) keel_waker_wake(pool->drain_waker);
    keel_os_mutex_unlock(&pool->gate);

    if (job.status == KEEL_IO_OK && out_res) *out_res = job.result;
    if (pin) keel_coro_unpin_freeze();
    return job.status;
}

keel_io_err_t keel_offload_pool_run(keel_offload_pool_t* pool, keel_blocking_fn_t fn, void* arg,
                                   keel_cancel_state_t* cancel, int64_t* out_res) {
    return offload_run(pool, fn, arg, cancel, out_res, false);
}

/* The default pool is process-owned. Explicit pools have a scoped drain API. */
static keel_offload_pool_t* default_offload_pool;
#if defined(_WIN32)
static INIT_ONCE default_pool_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK offload_init_default(PINIT_ONCE once, PVOID arg, PVOID* result) {
    (void)once;
    (void)arg;
    (void)result;
    default_offload_pool = keel_offload_pool_create(2, 64);
    return TRUE;
}
#else
static pthread_once_t default_pool_once = PTHREAD_ONCE_INIT;

static void offload_init_default(void) {
    default_offload_pool = keel_offload_pool_create(2, 64);
}
#endif

int64_t keel_ffi_offload_blocking(keel_blocking_fn_t fn, void* arg) {
    if (!fn) return 0;
    if (keel_current_carrier().hooks->is_coro) {
#if defined(_WIN32)
        InitOnceExecuteOnce(&default_pool_once, offload_init_default, NULL, NULL);
#else
        pthread_once(&default_pool_once, offload_init_default);
#endif
        int64_t result;
        if (default_offload_pool &&
            offload_run(default_offload_pool, fn, arg, NULL, &result, true) == KEEL_IO_OK)
            return result;
    }
    return fn(arg);
}

/* Linear positional file I/O. The loop gate serializes submission, completion,
 * and the move from the owner's table to the orphan table. */

enum { IOBUF_BUCKET_COUNT = 256, LINEAR_IO_CAPACITY = 64 };

struct keel_iobuf {
    keel_iobuf_t* next;
    void* data;
    size_t size;
    size_t alignment;
    keel_chunk_mgr_t* arena;
    keel_iobuf_state_t state;
};

static keel_wait_gate_t iobuf_gate;
static keel_iobuf_t* iobuf_buckets[IOBUF_BUCKET_COUNT];
static size_t iobuf_live;

static keel_iobuf_t** iobuf_link(const keel_iobuf_t* buf) {
    size_t bucket = ((uintptr_t)buf >> 4) % IOBUF_BUCKET_COUNT;
    keel_iobuf_t** link = &iobuf_buckets[bucket];
    while (*link && *link != buf) link = &(*link)->next;
    return link;
}

static size_t iobuf_page_size(void) {
#if defined(_WIN32)
    SYSTEM_INFO info;
    GetSystemInfo(&info);
    return info.dwPageSize;
#else
    long size = sysconf(_SC_PAGESIZE);
    return size > 0 ? (size_t)size : 0;
#endif
}

static keel_iobuf_t* iobuf_alloc(keel_chunk_mgr_t* arena, size_t size) {
    if (!size || size > INT_MAX) return NULL;
    size_t alignment = iobuf_page_size();
    if (!alignment) return NULL;
    keel_iobuf_t* buf = malloc(sizeof(*buf));
    if (!buf) return NULL;
    void* data;
    if (arena) {
        data = keel_chunk_mgr_alloc_aligned(arena, size, alignment);
        if (data && !kova_arena_dma_pin(arena, data)) data = NULL;
    } else {
        keel_allocator_t allocator = keel_system_allocator();
        data = allocator.alloc(allocator.ctx, (keel_layout_t){size, alignment}, NULL);
    }
    if (!data) {
        free(buf);
        return NULL;
    }

    *buf = (keel_iobuf_t){.data = data, .size = size, .alignment = alignment, .arena = arena,
                          .state = KEEL_IOBUF_OWNED_USER};
    keel_wait_gate_lock(&iobuf_gate);
    *iobuf_link(buf) = buf;
    ++iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);
    return buf;
}

keel_iobuf_t* keel_iobuf_alloc(size_t size) { return iobuf_alloc(NULL, size); }

keel_iobuf_t* keel_iobuf_alloc_arena(keel_chunk_mgr_t* arena, size_t size) {
    return arena ? iobuf_alloc(arena, size) : NULL;
}

static void iobuf_release_storage(void* arg) {
    keel_iobuf_t* buf = arg;
    if (buf->arena) {
        if (!kova_arena_dma_unpin(buf->arena, buf->data)) keel_rt_fatal_trap("E0981: missing arena I/O pin");
    } else {
        keel_allocator_t allocator = keel_system_allocator();
        allocator.free(allocator.ctx, buf->data, buf->size, buf->alignment);
    }
    free(buf);
}

static bool iobuf_delete(keel_iobuf_t* buf, keel_iobuf_state_t expected) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t** link = iobuf_link(buf);
    if (!*link || (*link)->state != expected) {
        keel_wait_gate_unlock(&iobuf_gate);
        return false;
    }
    *link = buf->next;
    buf->state = KEEL_IOBUF_FREED;
    --iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);

    keel_sched_run_cleanup_inline(KEEL_CLEANUP_RESOURCE_RELEASE, iobuf_release_storage, buf);
    return true;
}

bool keel_iobuf_free(keel_iobuf_t* buf) {
    return iobuf_delete(buf, KEEL_IOBUF_OWNED_USER);
}

static bool iobuf_move(keel_iobuf_t* buf, keel_iobuf_state_t from, keel_iobuf_state_t to) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t* known = *iobuf_link(buf);
    bool moved = known && known->state == from;
    if (moved) known->state = to;
    keel_wait_gate_unlock(&iobuf_gate);
    return moved;
}

void* keel_iobuf_data(keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    keel_iobuf_t* known = *iobuf_link(buf);
    void* data = known && known->state == KEEL_IOBUF_OWNED_USER ? known->data : NULL;
    keel_wait_gate_unlock(&iobuf_gate);
    return data;
}

size_t keel_iobuf_size(const keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    const keel_iobuf_t* known = *iobuf_link(buf);
    size_t size = known ? known->size : 0;
    keel_wait_gate_unlock(&iobuf_gate);
    return size;
}

keel_iobuf_state_t keel_iobuf_state(const keel_iobuf_t* buf) {
    keel_wait_gate_lock(&iobuf_gate);
    const keel_iobuf_t* known = *iobuf_link(buf);
    keel_iobuf_state_t state = known ? known->state : KEEL_IOBUF_FREED;
    keel_wait_gate_unlock(&iobuf_gate);
    return state;
}

size_t keel_iobuf_live_count(void) {
    keel_wait_gate_lock(&iobuf_gate);
    size_t count = iobuf_live;
    keel_wait_gate_unlock(&iobuf_gate);
    return count;
}

struct keel_inflight_io {
    keel_io_loop_t* loop;
    keel_iobuf_t* buf;
    keel_cleanup_node_t cleanup;
    keel_completion_t done;
    keel_io_result_t result;
    keel_wait_slot_core_t wait;
    uint64_t id;
    uint64_t offset;
    bool write;
    bool queued;
#if defined(_WIN32)
    HANDLE file;
    OVERLAPPED overlapped;
#else
    int file;
#if defined(__linux__)
    bool cancel_submitted;
#elif defined(__APPLE__) && defined(SIGEV_KEVENT)
    struct aiocb aio;
#endif
#endif
};

typedef struct {
    keel_inflight_io_t* entries[LINEAR_IO_CAPACITY];
    size_t count;
    size_t reaped;
} keel_orphan_cqe_table_t;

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
    size_t pending_cancels;
} linear_uring_t;
#endif

#if defined(_WIN32)
typedef NTSTATUS (NTAPI *linear_query_object_t)(HANDLE, OBJECT_INFORMATION_CLASS,
                                                PVOID, ULONG, PULONG);
#endif

struct keel_io_loop {
    keel_os_mutex_t gate;
    keel_os_thread_t driver;
    keel_io_backend_t backend;
    bool stopping;
    uint64_t generation;
    uint64_t sequence;
    keel_inflight_io_t* live[LINEAR_IO_CAPACITY];
    keel_orphan_cqe_table_t orphans;
#if defined(_WIN32)
    HANDLE port;
    linear_query_object_t query_object;
#else
    int poll_fd;
#if defined(__linux__)
    int control;
    linear_uring_t ring;
#endif
#endif
};

static size_t linear_io_slot(uint64_t id) { return (size_t)(id % LINEAR_IO_CAPACITY); }

static keel_inflight_io_t* linear_io_find(keel_io_loop_t* loop, size_t slot) {
    return loop->live[slot] ? loop->live[slot] : loop->orphans.entries[slot];
}

/* Kernel tickets carry the slot and submission sequence. The backend is
 * registered to exactly one loop generation, even if the loop address is
 * later reused. Build the identity from the delivered ticket. */
static keel_wait_identity_t linear_io_identity(const keel_io_loop_t* loop, uint64_t id) {
    return (keel_wait_identity_t){loop->generation, id / LINEAR_IO_CAPACITY, id};
}

static bool linear_io_completed(keel_inflight_io_t* io) {
    keel_wait_identity_t id = linear_io_identity(io->loop, io->id);
    return keel_wait_core_state(&io->wait, id.resource_gen, id.wait_token, id.in_flight_op_id)
        == KEEL_WAIT_CORE_COMPLETED;
}

static void linear_io_close_file(keel_inflight_io_t* io) {
    if (io->loop->backend == KEEL_IO_BACKEND_SIMULATED) return;
#if defined(_WIN32)
    CloseHandle(io->file);
#else
    close(io->file);
#endif
}

static void linear_io_reclaim(keel_io_loop_t* loop, size_t slot) {
    keel_inflight_io_t* io = loop->orphans.entries[slot];
    if (!iobuf_delete(io->buf, KEEL_IOBUF_ORPHANED_AWAITING_CQE)) {
        keel_rt_fatal_trap("linear I/O reclaimed before original completion");
    }
    loop->orphans.entries[slot] = NULL;
    --loop->orphans.count;
    ++loop->orphans.reaped;
    free(io);
}

typedef struct {
    keel_io_loop_t* loop;
    uint64_t id;
    keel_io_result_t result;
} linear_io_delivery_t;

static void linear_io_drain_completion(void* arg) {
    const linear_io_delivery_t* delivery = arg;
    keel_io_loop_t* loop = delivery->loop;
    uint64_t id = delivery->id;
    size_t slot = linear_io_slot(id);
    keel_inflight_io_t* io = linear_io_find(loop, slot);
    if (!io) return;
    keel_wait_identity_t identity = linear_io_identity(loop, id);
    int32_t action = keel_wait_core_complete_io(&io->wait, identity.resource_gen,
                                                 identity.wait_token, identity.in_flight_op_id);
    if (!action) return;
    linear_io_close_file(io);
    if (action == KEEL_WAIT_IO_QUIESCED) {
        linear_io_reclaim(loop, slot);
    } else {
        io->result = delivery->result;
        keel_completion_complete(&io->done);
    }
}

/* Retire backend ownership under loop->gate before returning. Only original
 * completions reach this path. Cancel acknowledgments retire no buffers. */
static void linear_io_complete(keel_io_loop_t* loop, uint64_t id, keel_io_result_t result) {
    linear_io_delivery_t delivery = {loop, id, result};
    keel_sched_run_cleanup_inline(KEEL_CLEANUP_IO_DRAIN, linear_io_drain_completion, &delivery);
}

static keel_io_result_t linear_io_result(const keel_inflight_io_t* io, size_t count, keel_io_err_t error) {
    if (error == KEEL_IO_OK && !io->write && !count) error = KEEL_IO_EOF;
    return (keel_io_result_t){count, error};
}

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
#endif

#if !defined(_WIN32)
static void linear_posix_do_work(keel_io_loop_t* loop) {
    for (size_t slot = 0; slot < LINEAR_IO_CAPACITY; ++slot) {
        keel_inflight_io_t* io = linear_io_find(loop, slot);
        if (!io || !io->queued) continue;
        io->queued = false;
        if (loop->orphans.entries[slot]) {
            linear_io_complete(loop, io->id, (keel_io_result_t){0, KEEL_IO_CANCELED});
            continue;
        }
        keel_os_mutex_unlock(&loop->gate);
        ssize_t rc;
        do {
            rc = io->write ? pwrite(io->file, io->buf->data, io->buf->size, (off_t)io->offset)
                           : pread(io->file, io->buf->data, io->buf->size, (off_t)io->offset);
        } while (rc < 0 && errno == EINTR);
        keel_io_result_t result = linear_io_result(io, rc < 0 ? 0 : (size_t)rc,
                                                    rc < 0 ? linear_io_errno(errno) : KEEL_IO_OK);
        keel_os_mutex_lock(&loop->gate);
        linear_io_complete(loop, io->id, result);
    }
}

static bool linear_io_open_file(keel_inflight_io_t* io, intptr_t fd) {
    if (fd < 0 || fd > INT_MAX) return false;
    int file = fcntl((int)fd, F_DUPFD_CLOEXEC, 0);
    if (file < 0) return false;
    struct stat info;
    int flags = fcntl(file, F_GETFL);
    if (flags < 0 || fstat(file, &info) != 0 || !S_ISREG(info.st_mode) ||
        (io->write ? ((flags & O_ACCMODE) == O_RDONLY || (flags & O_APPEND))
                   : (flags & O_ACCMODE) == O_WRONLY)) {
        close(file);
        return false;
    }
    io->file = file;
    return true;
}
#endif

#if defined(__linux__)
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

static bool linear_uring_submit(linear_uring_t* ring, struct io_uring_sqe sqe) {
    unsigned tail = atomic_load_explicit(ring->sq_tail, memory_order_relaxed);
    if (atomic_load_explicit(ring->sq_head, memory_order_acquire) != tail) return false;
    unsigned index = tail & ring->sq_mask;
    ring->sqes[index] = sqe;
    ring->sq_array[index] = index;
    atomic_store_explicit(ring->sq_tail, tail + 1, memory_order_release);
    for (;;) {
        long submitted = syscall(SYS_io_uring_enter, ring->fd, 1u, 0u, 0u, NULL, 0u);
        int error = errno;
        if (submitted == 1 || atomic_load_explicit(ring->sq_head, memory_order_acquire) != tail) return true;
        if (submitted < 0 && error == EINTR) continue;
        /* This ring has one serialized submitter and no SQPOLL. The kernel
         * has returned without consuming the SQE, so restoring tail is safe. */
        atomic_store_explicit(ring->sq_tail, tail, memory_order_release);
        return false;
    }
}

static void linear_uring_drain(keel_io_loop_t* loop) {
    linear_uring_t* ring = &loop->ring;
    unsigned head = atomic_load_explicit(ring->cq_head, memory_order_relaxed);
    unsigned tail = atomic_load_explicit(ring->cq_tail, memory_order_acquire);
    while (head != tail) {
        struct io_uring_cqe cqe = ring->cqes[head & ring->cq_mask];
        atomic_store_explicit(ring->cq_head, ++head, memory_order_release);
        if (!cqe.user_data) {
            if (!ring->pending_cancels) keel_rt_fatal_trap("unmatched file I/O cancel acknowledgment");
            --ring->pending_cancels;
            continue;
        }
        keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(cqe.user_data));
        if (!io || io->id != cqe.user_data) continue;
        size_t count = cqe.res < 0 ? 0 : (size_t)cqe.res;
        keel_io_err_t error = cqe.res < 0 ? linear_io_errno(-cqe.res) : KEEL_IO_OK;
        linear_io_complete(loop, cqe.user_data, linear_io_result(io, count, error));
    }
}

static bool linear_uring_cancel(keel_io_loop_t* loop, keel_inflight_io_t* io) {
    linear_uring_t* ring = &loop->ring;
    if (io->cancel_submitted) return true;
    if (ring->pending_cancels >= LINEAR_IO_CAPACITY) return false;
    struct io_uring_sqe sqe = {.opcode = IORING_OP_ASYNC_CANCEL, .fd = -1, .addr = io->id};
    if (!linear_uring_submit(ring, sqe)) return false;
    ++ring->pending_cancels;
    io->cancel_submitted = true;
    return true;
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    signal_eventfd(loop->control);
}

static bool linear_backend_init(keel_io_loop_t* loop) {
    loop->poll_fd = epoll_create1(EPOLL_CLOEXEC);
    if (loop->poll_fd < 0) return false;
    loop->control = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    struct epoll_event readable = {.events = EPOLLIN};
    if (loop->control < 0 || epoll_ctl(loop->poll_fd, EPOLL_CTL_ADD, loop->control, &readable) < 0) {
        if (loop->control >= 0) close(loop->control);
        close(loop->poll_fd);
        return false;
    }
    loop->backend = KEEL_IO_BACKEND_EPOLL;
    /* io_uring is opt-in for positional file I/O. Keep epoll if the
     * kernel, sandbox, or required operations are unavailable. */
    const char* uring = getenv("KEEL_IO_URING");
    if (uring && strcmp(uring, "1") == 0 && linear_uring_init(&loop->ring)) {
        if (epoll_ctl(loop->poll_fd, EPOLL_CTL_ADD, loop->ring.fd, &readable) == 0) {
            loop->backend = KEEL_IO_BACKEND_IO_URING;
        } else {
            linear_uring_destroy(&loop->ring);
        }
    }
    return true;
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    if (loop->backend == KEEL_IO_BACKEND_IO_URING) linear_uring_destroy(&loop->ring);
    close(loop->control);
    close(loop->poll_fd);
}

static bool linear_backend_submit(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    if (loop->backend == KEEL_IO_BACKEND_EPOLL) {
        io->queued = true;
        linear_backend_signal(loop);
        return true;
    }
    struct io_uring_sqe sqe = {
        .opcode = io->write ? IORING_OP_WRITE : IORING_OP_READ,
        .flags = IOSQE_ASYNC, .fd = io->file, .off = io->offset,
        .addr = (uintptr_t)io->buf->data, .len = (uint32_t)io->buf->size, .user_data = io->id,
    };
    return linear_uring_submit(&loop->ring, sqe);
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    if (loop->backend == KEEL_IO_BACKEND_IO_URING && !linear_uring_cancel(loop, io)) {
        linear_backend_signal(loop);
    }
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    keel_os_mutex_lock(&loop->gate);
    for (;;) {
        bool retry_cancel = false;
        if (loop->backend == KEEL_IO_BACKEND_IO_URING) {
            linear_uring_drain(loop);
            for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
                keel_inflight_io_t* io = loop->orphans.entries[i];
                if (io && !linear_uring_cancel(loop, io)) retry_cancel = true;
            }
        } else {
            linear_posix_do_work(loop);
        }
        if (loop->stopping && !loop->orphans.count && !loop->ring.pending_cancels) break;
        keel_os_mutex_unlock(&loop->gate);
        struct epoll_event events[2];
        int ready = epoll_wait(loop->poll_fd, events, 2, retry_cancel ? 10 : -1);
        if (ready < 0 && errno != EINTR) keel_rt_fatal_trap("file I/O epoll wait failed");
        drain_eventfd(loop->control);
        keel_os_mutex_lock(&loop->gate);
    }
    keel_os_mutex_unlock(&loop->gate);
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

static bool linear_io_open_file(keel_inflight_io_t* io, intptr_t fd) {
    HANDLE file = (HANDLE)fd;
    if (!file || file == INVALID_HANDLE_VALUE) return false;
    HANDLE process = GetCurrentProcess();
    HANDLE stable;
    if (!DuplicateHandle(process, file, process, &stable, 0, FALSE, DUPLICATE_SAME_ACCESS)) return false;
    ACCESS_MASK access = io->write ? FILE_WRITE_DATA : FILE_READ_DATA;
    PUBLIC_OBJECT_BASIC_INFORMATION object;
    FILE_STANDARD_INFO standard;
    io->file = INVALID_HANDLE_VALUE;
    if (GetFileType(stable) == FILE_TYPE_DISK &&
        io->loop->query_object(stable, ObjectBasicInformation, &object, sizeof(object), NULL) == 0 &&
        (object.GrantedAccess & access) == access &&
        GetFileInformationByHandleEx(stable, FileStandardInfo, &standard, sizeof(standard)) &&
        !standard.Directory) {
        /* A duplicate shares the original's IOCP association. Reopen the
         * file by handle with access bounded by the caller's grant. */
        io->file = ReOpenFile(stable, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              FILE_FLAG_OVERLAPPED);
    }
    CloseHandle(stable);
    return io->file != INVALID_HANDLE_VALUE;
}

static bool linear_backend_init(keel_io_loop_t* loop) {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    if (!ntdll) return false;
    FARPROC symbol = GetProcAddress(ntdll, "NtQueryObject");
    if (!symbol) return false;
    memcpy(&loop->query_object, &symbol, sizeof(symbol));
    loop->port = CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1);
    loop->backend = KEEL_IO_BACKEND_IOCP;
    return loop->port != NULL;
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    CloseHandle(loop->port);
}

static bool linear_backend_submit(keel_inflight_io_t* io) {
    keel_io_loop_t* loop = io->loop;
    ULONG_PTR ticket = (ULONG_PTR)io->id;
    if ((uint64_t)ticket != io->id ||
        !CreateIoCompletionPort(io->file, loop->port, ticket, 0)) return false;
    io->overlapped.Offset = (DWORD)io->offset;
    io->overlapped.OffsetHigh = (DWORD)(io->offset >> 32);
    DWORD unused;
    BOOL ok = io->write ? WriteFile(io->file, io->buf->data, (DWORD)io->buf->size, &unused, &io->overlapped)
                        : ReadFile(io->file, io->buf->data, (DWORD)io->buf->size, &unused, &io->overlapped);
    if (!ok) {
        DWORD error = GetLastError();
        if (error != ERROR_IO_PENDING) {
            /* An immediate error generates no packet. No kernel use remains. */
            linear_io_complete(loop, io->id, linear_io_result(io, 0, linear_win_error(error)));
        }
    }
    return true;
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    (void)CancelIoEx(io->file, &io->overlapped);
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    if (!PostQueuedCompletionStatus(loop->port, 0, 0, NULL)) {
        keel_rt_fatal_trap("file I/O completion port wake failed");
    }
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    for (;;) {
        DWORD count;
        ULONG_PTR key;
        OVERLAPPED* overlap = NULL;
        BOOL ok = GetQueuedCompletionStatus(loop->port, &count, &key, &overlap, INFINITE);
        DWORD error = ok ? ERROR_SUCCESS : GetLastError();
        if (!overlap && !ok) keel_rt_fatal_trap("file I/O completion port wait failed");
        keel_os_mutex_lock(&loop->gate);
        if (overlap) {
            /* The completion key belongs to this submission. Resolve it
             * before using the overlapped address, which may have been reused. */
            uint64_t id = (uint64_t)key;
            keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(id));
            if (io && io->id == id && overlap == &io->overlapped)
                linear_io_complete(loop, id, linear_io_result(io, count, linear_win_error(error)));
        }
        bool drained = loop->stopping && !loop->orphans.count;
        keel_os_mutex_unlock(&loop->gate);
        if (drained) return;
    }
}

#else
static int linear_kqueue_control(keel_io_loop_t* loop, uint16_t flags, uint32_t fflags) {
#if defined(__APPLE__)
    int rc;
    struct kevent64_s control = {.filter = EVFILT_USER, .flags = flags, .fflags = fflags};
    do {
        rc = kevent64(loop->poll_fd, &control, 1, NULL, 0, 0, NULL);
    } while (rc < 0 && errno == EINTR);
    return rc;
#else
    struct kevent control;
    EV_SET(&control, 0, EVFILT_USER, flags, fflags, 0, NULL);
    return kqueue_change(loop->poll_fd, &control);
#endif
}

static bool linear_backend_init(keel_io_loop_t* loop) {
#if defined(__APPLE__) || defined(__FreeBSD__)
    loop->poll_fd = kqueue();
    if (loop->poll_fd < 0) return false;
    (void)fcntl(loop->poll_fd, F_SETFD, FD_CLOEXEC);
    if (!loop->poll_fd) {
        int fd = fcntl(loop->poll_fd, F_DUPFD_CLOEXEC, 1);
        close(loop->poll_fd);
        if (fd < 0) return false;
        loop->poll_fd = fd;
    }
    if (linear_kqueue_control(loop, EV_ADD | EV_CLEAR, 0) < 0) {
        close(loop->poll_fd);
        return false;
    }
    loop->backend = KEEL_IO_BACKEND_KQUEUE;
    return true;
#else
    (void)loop;
    return false;
#endif
}

static void linear_backend_destroy(keel_io_loop_t* loop) {
    close(loop->poll_fd);
}

static void linear_backend_signal(keel_io_loop_t* loop);

static bool linear_backend_submit(keel_inflight_io_t* io) {
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
    io->aio.aio_fildes = io->file;
    io->aio.aio_offset = (off_t)io->offset;
    io->aio.aio_buf = io->buf->data;
    io->aio.aio_nbytes = io->buf->size;
    io->aio.aio_sigevent.sigev_notify = SIGEV_KEVENT;
    io->aio.aio_sigevent.sigev_signo = io->loop->poll_fd;
    io->aio.aio_sigevent.sigev_value.sival_ptr = (void*)(uintptr_t)io->id;
    if ((io->write ? aio_write(&io->aio) : aio_read(&io->aio)) == 0) return true;
    if (errno != EINVAL && errno != EAGAIN && errno != ENOSYS && errno != EOPNOTSUPP) return false;
#endif
    /* Older Darwin kernels lack SIGEV_KEVENT. Run the positional syscall
     * on the kqueue driver and dispatch its original completion there. */
    io->queued = true;
    linear_backend_signal(io->loop);
    return true;
}

static void linear_backend_cancel(keel_inflight_io_t* io) {
    /* Darwin can omit EVFILT_AIO for requests canceled in its AIO queue.
     * The orphan remains armed until the ordinary completion arrives. */
    (void)io;
}

static void linear_backend_signal(keel_io_loop_t* loop) {
    if (linear_kqueue_control(loop, 0, NOTE_TRIGGER) < 0) keel_rt_fatal_trap("file I/O kqueue wake failed");
}

static void linear_backend_driver(void* arg) {
    keel_io_loop_t* loop = arg;
    keel_os_mutex_lock(&loop->gate);
    for (;;) {
        linear_posix_do_work(loop);
        if (loop->stopping && !loop->orphans.count) break;
        keel_os_mutex_unlock(&loop->gate);
#if defined(__APPLE__)
        struct kevent64_s events[16];
        int count = kevent64(loop->poll_fd, NULL, 0, events, 16, 0, NULL);
#else
        struct kevent events[16];
        int count = kevent(loop->poll_fd, NULL, 0, events, 16, NULL);
#endif
        if (count < 0 && errno != EINTR) keel_rt_fatal_trap("file I/O kqueue wait failed");
        keel_os_mutex_lock(&loop->gate);
#if defined(__APPLE__) && defined(SIGEV_KEVENT)
        for (int i = 0; i < count; ++i) {
            if (events[i].filter != EVFILT_AIO) continue;
            uint64_t id = events[i].udata;
            keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(id));
            if (!io || io->id != id) continue;
            /* Darwin consumes the AIO result when it delivers EVFILT_AIO. */
            int error = (int)events[i].ext[0];
            int64_t rc = (int64_t)events[i].ext[1];
            linear_io_complete(loop, id, linear_io_result(io, rc < 0 ? 0 : (size_t)rc, linear_io_errno(error)));
        }
#endif
    }
    keel_os_mutex_unlock(&loop->gate);
}
#endif

static keel_io_loop_t* linear_loop_create(bool simulated) {
    keel_io_loop_t* loop = calloc(1, sizeof(*loop));
    if (!loop) return NULL;
    if (!keel_os_mutex_init(&loop->gate)) goto free_loop;
    loop->generation = keel_wait_next_token();
    if (simulated) {
        loop->backend = KEEL_IO_BACKEND_SIMULATED;
        return loop;
    }
    if (!linear_backend_init(loop)) goto destroy_gate;
    if (keel_os_thread_start(&loop->driver, linear_backend_driver, loop)) return loop;
    linear_backend_destroy(loop);
destroy_gate:
    keel_os_mutex_destroy(&loop->gate);
free_loop:
    free(loop);
    return NULL;
}

keel_io_loop_t* keel_io_loop_create(void) { return linear_loop_create(false); }
keel_io_loop_t* keel_io_loop_create_simulated(void) { return linear_loop_create(true); }
keel_io_backend_t keel_io_loop_backend(const keel_io_loop_t* loop) { return loop->backend; }

bool keel_io_loop_destroy(keel_io_loop_t* loop) {
    if (!loop) return true;
    keel_os_mutex_lock(&loop->gate);
    for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
        if (loop->live[i]) {
            keel_os_mutex_unlock(&loop->gate);
            return false;
        }
    }
    bool simulated = loop->backend == KEEL_IO_BACKEND_SIMULATED;
    if (simulated && loop->orphans.count) {
        keel_os_mutex_unlock(&loop->gate);
        return false;
    }
    loop->stopping = true;
    if (!simulated) linear_backend_signal(loop);
    keel_os_mutex_unlock(&loop->gate);
    if (!simulated) {
        keel_os_thread_join(loop->driver);
        linear_backend_destroy(loop);
    }
    keel_os_mutex_destroy(&loop->gate);
    free(loop);
    return true;
}

static void linear_io_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_inflight_io_t* io = ctx;
    keel_io_loop_t* loop = io->loop;
    keel_os_mutex_lock(&loop->gate);
    if (!iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_ORPHANED_AWAITING_CQE)) {
        keel_rt_fatal_trap("file I/O orphan ownership mismatch");
    }
    size_t slot = linear_io_slot(io->id);
    loop->live[slot] = NULL;
    loop->orphans.entries[slot] = io;
    ++loop->orphans.count;
    keel_wait_identity_t id = linear_io_identity(loop, io->id);
    if (!keel_wait_core_cancel(&io->wait, id.resource_gen, id.wait_token, id.in_flight_op_id)) {
        /* If delivery won, the backend reference has already been retired. */
        if (!linear_io_completed(io)) keel_rt_fatal_trap("invalid file I/O cleanup state");
        linear_io_reclaim(loop, slot);
    } else if (loop->backend != KEEL_IO_BACKEND_SIMULATED) {
        linear_backend_cancel(io);
    }
    keel_os_mutex_unlock(&loop->gate);
}

static keel_inflight_io_t* linear_io_submit(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf,
                                           uint64_t offset, bool write) {
    if (!loop || !buf || !*buf || offset > INT64_MAX ||
        !keel_cap_require(write ? KEEL_CAP_FS_WRITE : KEEL_CAP_FS_READ) ||
        keel_task_is_canceled() || keel_cancel_is_canceled(keel_task_io_cancel())) return NULL;
    keel_inflight_io_t* io = calloc(1, sizeof(*io));
    if (!io) return NULL;
    io->loop = loop;
    io->buf = *buf;
    io->offset = offset;
    io->write = write;
    keel_completion_init(&io->done);
    keel_os_mutex_lock(&loop->gate);
    size_t slot = 0;
    while (slot < LINEAR_IO_CAPACITY && linear_io_find(loop, slot)) ++slot;
    if (loop->stopping || slot == LINEAR_IO_CAPACITY ||
        loop->sequence == UINT64_MAX / LINEAR_IO_CAPACITY ||
        !iobuf_move(io->buf, KEEL_IOBUF_OWNED_USER, KEEL_IOBUF_IN_FLIGHT_KERNEL)) goto fail;
    if (io->buf->size > INT64_MAX - offset) goto restore_buf;

    bool simulated = loop->backend == KEEL_IO_BACKEND_SIMULATED;
    if (!simulated && !linear_io_open_file(io, fd)) goto restore_buf;
    io->id = (++loop->sequence * LINEAR_IO_CAPACITY) + slot;
    keel_wait_identity_t identity = linear_io_identity(loop, io->id);
    if (!keel_wait_core_init(&io->wait, identity.resource_gen, identity.wait_token, identity.in_flight_op_id))
        keel_rt_fatal_trap("failed to initialize a file I/O wait");
    loop->live[slot] = io;
    keel_cleanup_push(&io->cleanup, KEEL_CLEANUP_KIND_USING, linear_io_cleanup, io);
    if (!simulated && !linear_backend_submit(io)) {
        keel_cleanup_remove(&io->cleanup);
        loop->live[slot] = NULL;
        linear_io_close_file(io);
        goto restore_buf;
    }
    *buf = NULL;
    keel_os_mutex_unlock(&loop->gate);
    keel_wait_obs_emit(KEEL_WAIT_OBS_IO_SUBMIT, identity);
    return io;

restore_buf:
    iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_OWNED_USER);
fail:
    keel_os_mutex_unlock(&loop->gate);
    free(io);
    return NULL;
}

keel_inflight_io_t* keel_io_submit_read(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset) {
    return linear_io_submit(loop, fd, buf, offset, false);
}

keel_inflight_io_t* keel_io_submit_write(keel_io_loop_t* loop, intptr_t fd, keel_iobuf_t** buf, uint64_t offset) {
    return linear_io_submit(loop, fd, buf, offset, true);
}

uint64_t keel_io_inflight_id(const keel_inflight_io_t* io) { return io ? io->id : 0; }

void keel_io_cancel_inflight(keel_inflight_io_t* io) {
    if (!io) return;
    keel_cleanup_remove(&io->cleanup);
    linear_io_cleanup(io, KEEL_CLEANUP_CANCEL);
}

keel_io_err_t keel_io_await_inflight(keel_inflight_io_t* io, keel_io_result_t* out_res, keel_iobuf_t** out_iobuf) {
    if (!io || !out_res || !out_iobuf) return KEEL_IO_OTHER;
    keel_cleanup_node_t* node = keel_cleanup_top();
    while (node && node != &io->cleanup) node = node->prev;
    if (!node || !node->armed) return KEEL_IO_PERMISSION_DENIED;
    *out_iobuf = NULL;
    keel_wait_status_t status = keel_completion_wait(&io->done, keel_task_io_cancel(), 0);
    if (status != KEEL_WAIT_OK) {
        keel_io_cancel_inflight(io);
        if (status == KEEL_WAIT_CANCELED) return KEEL_IO_CANCELED;
        if (status == KEEL_WAIT_TIMED_OUT) return KEEL_IO_WOULD_BLOCK;
        return KEEL_IO_OTHER;
    }

    keel_cleanup_remove(&io->cleanup);
    keel_io_loop_t* loop = io->loop;
    keel_os_mutex_lock(&loop->gate);
    if (!linear_io_completed(io) || !iobuf_move(io->buf, KEEL_IOBUF_IN_FLIGHT_KERNEL, KEEL_IOBUF_OWNED_USER)) {
        keel_rt_fatal_trap("file I/O completion ownership mismatch");
    }
    loop->live[linear_io_slot(io->id)] = NULL;
    *out_res = io->result;
    *out_iobuf = io->buf;
    keel_os_mutex_unlock(&loop->gate);
    free(io);
    return KEEL_IO_OK;
}

size_t keel_io_orphan_count(keel_io_loop_t* loop) {
    if (!loop) return 0;
    keel_os_mutex_lock(&loop->gate);
    size_t count = loop->orphans.count;
    keel_os_mutex_unlock(&loop->gate);
    return count;
}

bool keel_io_sim_post_cqe(keel_io_loop_t* loop, uint64_t id, keel_io_result_t result) {
    if (!loop || loop->backend != KEEL_IO_BACKEND_SIMULATED) return false;
    keel_os_mutex_lock(&loop->gate);
    keel_inflight_io_t* io = linear_io_find(loop, linear_io_slot(id));
    bool posted = io && io->id == id && !linear_io_completed(io) && !io->queued && result.transferred <= io->buf->size;
    if (posted) {
        io->queued = true;
        io->result = result;
    }
    keel_os_mutex_unlock(&loop->gate);
    return posted;
}

size_t keel_io_reap_orphans(keel_io_loop_t* loop) {
    if (!loop) return 0;
    keel_os_mutex_lock(&loop->gate);
    if (loop->backend == KEEL_IO_BACKEND_SIMULATED) {
        for (size_t i = 0; i < LINEAR_IO_CAPACITY; ++i) {
            keel_inflight_io_t* io = linear_io_find(loop, i);
            if (io && io->queued) {
                io->queued = false;
                linear_io_complete(loop, io->id, io->result);
            }
        }
    }
    size_t count = loop->orphans.reaped;
    loop->orphans.reaped = 0;
    keel_os_mutex_unlock(&loop->gate);
    return count;
}
