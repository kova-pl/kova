#include "keel/runtime/rt_conc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_types.h"
#include "rt_cancel_internal.h"
#include "rt_sched_sync_internal.h"

#if defined(__linux__)
#include "flight_recorder.h"
#pragma weak keel_obs_flight_lock_wait
#endif

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#include <malloc.h>
#endif

#if defined(_MSC_VER)
/* LLD/COFF resolves externals in extracted archive members before /OPT:REF.
 * The cold seed never calls these leaf APIs. Normal links resolve their
 * strong definitions from kova_rt_core, as with the vthread entry fallback. */
_Noreturn void keel_sync_kova_archive_required(void) {
    keel_rt_fatal_trap("native sync operation requires libkova_rt_core.a");
}
#define KEEL_SYNC_COFF_FALLBACK(name) \
    __pragma(comment(linker, "/alternatename:" #name "=keel_sync_kova_archive_required"))
KEEL_SYNC_COFF_FALLBACK(keel_comutex_init)
KEEL_SYNC_COFF_FALLBACK(keel_comutex_lock)
KEEL_SYNC_COFF_FALLBACK(keel_comutex_unlock)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_close)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_create)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_create_with_permits)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_finish_permit)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_recv_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_reserve_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_send_wait)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_recv)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_recv_status)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_try_send_status)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_wait_op_arm_recv)
KEEL_SYNC_COFF_FALLBACK(keel_mpmc_chan_wait_op_arm_send)
KEEL_SYNC_COFF_FALLBACK(keel_select_wait)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_acquire_wait)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_init)
KEEL_SYNC_COFF_FALLBACK(keel_semaphore_release)
KEEL_SYNC_COFF_FALLBACK(keel_wait_queue_push)
#undef KEEL_SYNC_COFF_FALLBACK
#endif

void keel_supervisor_init(keel_supervisor_t* sup, size_t max_detached) {
    memset(sup, 0, sizeof(*sup));
    sup->max_detached = max_detached;
    keel_task_mgr_init(&sup->mgr, KEEL_CONC_ISOLATED, max_detached);
    keel_cancel_init(&sup->shutdown_cancel, NULL, 0);
}

keel_spawn_err_t keel_supervisor_spawn_detached(keel_supervisor_t* sup, keel_coro_fn_t fn, void* arg) {
    if (sup->stopping) return KEEL_SPAWN_SHUTTING_DOWN;
    if (sup->spawned_detached >= sup->max_detached) return KEEL_SPAWN_OVERLOADED;
    keel_spawn_err_t rc = keel_task_mgr_spawn(&sup->mgr, fn, arg);
    if (rc == KEEL_SPAWN_OK) sup->spawned_detached++;
    return rc;
}

void keel_supervisor_shutdown_and_drain(keel_supervisor_t* sup, keel_chunk_pool_t* pool, void* stuck_chunk) {
    sup->stopping = true;
    keel_cancel_trigger(&sup->shutdown_cancel);
    keel_task_mgr_run_all(&sup->mgr);
    keel_task_mgr_shutdown(&sup->mgr);
    if (pool && stuck_chunk) {
        keel_chunk_pool_freeze_64k(pool, stuck_chunk);
        sup->frozen_chunk_alerts++;
    }
}
