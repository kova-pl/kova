#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "rt_sched_tpc.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(__APPLE__)
#include <mach/mach.h>
#elif defined(__linux__)
#include <dirent.h>
#elif defined(_WIN32)
#include <tlhelp32.h>
#endif
#ifndef _WIN32
#include <unistd.h>
#endif

#define CHECK(test) do { if (!(test)) { fprintf(stderr, "line %d: %s\n", __LINE__, #test); abort(); } } while (0)

static unsigned thread_count(void) {
    unsigned count = 0;
#if defined(__APPLE__)
    thread_act_array_t list;
    mach_msg_type_number_t n;
    CHECK(task_threads(mach_task_self(), &list, &n) == KERN_SUCCESS);
    count = n;
    for (unsigned i = 0; i < n; ++i) mach_port_deallocate(mach_task_self(), list[i]);
    vm_deallocate(mach_task_self(), (vm_address_t)list, n * sizeof(*list));
#elif defined(__linux__)
    DIR* dir = opendir("/proc/self/task");
    CHECK(dir);
    struct dirent* e;
    while ((e = readdir(dir))) if (e->d_name[0] != '.') ++count;
    closedir(dir);
#elif defined(_WIN32)
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
    THREADENTRY32 e = {.dwSize = sizeof(e)};
    CHECK(snap != INVALID_HANDLE_VALUE && Thread32First(snap, &e));
    do {
        if (e.th32OwnerProcessID == GetCurrentProcessId()) ++count;
    } while (Thread32Next(snap, &e));
    CloseHandle(snap);
#endif
    return count;
}

typedef struct {
    kova_tpc_group_t* group;
    unsigned id;
    keel_os_thread_id_t owner;
    keel_reactor_t *reactor, *retained;
    atomic_bool receiving;
    int64_t channel, slot, received, manager;
    int32_t status;
    unsigned drops, resumes;
#ifndef _WIN32
    int pipe_fd[2];
    atomic_bool waiting, armed;
#endif
} probe_t;

typedef struct {
    keel_coro_frame_hdr_t hdr;
    probe_t* probe;
} frame_t;

static void check_owner(probe_t* p) {
    CHECK(keel_os_thread_is_current(p->owner));
    CHECK(kova_tpc_current_id() == p->id);
    CHECK(kova_tpc_local_manager() == p->manager);
    CHECK(kova_tpc_local_reactor() == p->reactor);
    CHECK(keel_default_reactor() == p->retained);
    CHECK(keel_vthread_worker_index() == -1);
    if (kova_tpc_affinity(p->group, p->id) == KOVA_TPC_PINNED) {
#if defined(__linux__)
        CHECK(sched_getcpu() == kova_tpc_cpu(p->group, p->id));
#elif defined(_WIN32)
        CHECK(GetCurrentProcessorNumber() == (DWORD)kova_tpc_cpu(p->group, p->id));
#else
        abort();
#endif
    }
}

static int32_t resume(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    probe_t* p = ((frame_t*)hdr)->probe;
    check_owner(p);
    CHECK(keel_vthread_pump(p->manager, 1) == -1);
    CHECK(kova_sched_shard_drive(kova_tpc_endpoint(p->group, p->id), 0) == -1);
    switch (p->resumes++) {
    case 0:
        CHECK(keel_reactor_sleep_ns(p->reactor, 1000000, NULL) == KEEL_IO_OK);
#ifndef _WIN32
        atomic_store(&p->waiting, true);
        CHECK(keel_reactor_wait_fd(p->reactor, p->pipe_fd[0], KEEL_REACTOR_READ, NULL,
                                   keel_monotonic_now_ns() + 3000000000ULL) == KEEL_IO_OK);
        char value;
        CHECK(read(p->pipe_fd[0], &value, 1) == 1 && value == 's');
#endif
        CHECK(keel_sl_yield_init(ctx, NULL));
        break;
    case 1:
        CHECK(keel_sl_sleep_init(ctx, 2000000, &p->status));
        break;
    case 2:
        CHECK(p->status == KEEL_IO_OK);
        CHECK(keel_sl_chan_recv_init(ctx, p->channel, p->slot, &p->received));
        atomic_store(&p->receiving, true);
        break;
    case 3:
        CHECK(p->received == KEEL_WAIT_OK && keel_vthread_slot_value(p->slot) == 42);
        CHECK(keel_sl_reactor_sleep_init(ctx, NULL, 2000000, NULL, &p->status));
        break;
#ifndef _WIN32
    case 4:
        CHECK(p->status == KEEL_IO_OK);
        CHECK(keel_sl_reactor_wait_fd_init(ctx, NULL, p->pipe_fd[0], KEEL_REACTOR_READ,
                                           NULL, keel_monotonic_now_ns() + 3000000000ULL, &p->status));
        atomic_store(&p->armed, true);
        break;
#endif
    default:
        CHECK(p->status == KEEL_IO_OK);
        hdr->flags |= KEEL_CORO_HDR_COMPLETED;
        return KEEL_POLL_READY;
    }
    return KEEL_POLL_TAILCALL;
}

static int32_t drop(keel_coro_frame_hdr_t* hdr, keel_task_ctx_t* ctx) {
    probe_t* p = ((frame_t*)hdr)->probe;
    check_owner(p);
    CHECK(++p->drops == 1);
    keel_task_frame_free(ctx, hdr, hdr->async_hdr.frame_size, hdr->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* init(keel_task_ctx_t* ctx, void* arg, void* out) {
    (void)out;
    uint32_t flags = 0;
    frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f);
    memset(f, 0, sizeof(*f));
    f->probe = arg;
    check_owner(f->probe);
    keel_coro_frame_link(ctx, &f->hdr, resume, drop, "tpc.owner", sizeof(*f), flags);
    return &f->hdr;
}

static void launch(void* arg) {
    probe_t* p = arg;
    p->owner = keel_os_thread_id();
    p->manager = kova_tpc_local_manager();
    p->reactor = kova_tpc_local_reactor();
    p->retained = keel_default_reactor();
    CHECK(p->manager && p->reactor && p->retained && p->retained != p->reactor);
    CHECK(!keel_vthread_spawn_stackless_frame(p->manager, init, p, NULL));
}

static void await_flag(atomic_bool* flag) {
    uint64_t end = keel_monotonic_now_ns() + 5000000000ULL;
    while (!atomic_load(flag)) {
        CHECK(keel_monotonic_now_ns() < end);
        keel_wait_spin_yield();
    }
}

int main(void) {
    CHECK(keel_default_reactor());
    unsigned baseline = thread_count();
    kova_tpc_group_t* g = kova_tpc_start(2, 4, false);
    CHECK(g && (!baseline || thread_count() == baseline + 2));
    probe_t p[2] = {0};
    for (unsigned i = 0; i < 2; ++i) {
        p[i].group = g;
        p[i].id = i;
        p[i].channel = keel_vthread_chan_create(1);
        p[i].slot = keel_vthread_slot_create();
#ifndef _WIN32
        CHECK(!pipe(p[i].pipe_fd));
#endif
        CHECK(kova_sched_shard_submit(kova_tpc_endpoint(g, i), launch, &p[i]));
    }
    for (unsigned i = 0; i < 2; ++i) {
#ifndef _WIN32
        await_flag(&p[i].waiting);
        CHECK(write(p[i].pipe_fd[1], "s", 1) == 1);
#endif
        await_flag(&p[i].receiving);
        CHECK(keel_vthread_pump(p[i].manager, 1) == -1);
        CHECK(keel_vthread_chan_send(p[i].channel, 42) == KEEL_WAIT_OK);
#ifndef _WIN32
        await_flag(&p[i].armed);
        CHECK(write(p[i].pipe_fd[1], "a", 1) == 1);
#endif
    }
    CHECK(p[0].reactor != p[1].reactor && p[0].manager != p[1].manager);
    CHECK(!baseline || thread_count() == baseline + 2);
    CHECK(kova_tpc_join(g));
    for (unsigned i = 0; i < 2; ++i) {
        CHECK(p[i].drops == 1);
        CHECK(p[i].retained == keel_default_reactor());
        CHECK(keel_reactor_sleep_ns(p[i].retained, 1000000, NULL) == KEEL_IO_OK);
        keel_vthread_chan_destroy(p[i].channel);
        keel_vthread_slot_destroy(p[i].slot);
#ifndef _WIN32
        close(p[i].pipe_fd[0]);
        close(p[i].pipe_fd[1]);
#endif
    }
    kova_tpc_destroy(g);
    return 0;
}
