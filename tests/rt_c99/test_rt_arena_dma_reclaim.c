#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wc11-extensions"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#include "keel/runtime/rt_alloc.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

#undef NDEBUG
#include <assert.h>
#include <stdio.h>
#include <string.h>

static void dispose_arena(void* arg) {
    keel_chunk_mgr_dispose(arg);
    keel_chunk_pool_reclaim_idle();
}

static void exercise_late_completion(size_t bytes) {
    keel_chunk_pool_reclaim_idle();
    size_t baseline = keel_global_chunk_pool_stats().checked_out;
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
    assert(arena);
    unsigned char* data = keel_chunk_mgr_alloc_bytes(arena, bytes);
    assert(data);
    memset(data, 0xa5, bytes);

    assert(kova_arena_dma_pin(arena, data));
    /* This second operation starts in a later page of the oversized chunk. */
    unsigned char* tail = data + bytes - 1;
    assert(kova_arena_dma_pin(arena, tail));
    assert(keel_chunk_mgr_stats(arena).active_borrows == 2);
    assert(!kova_arena_dma_unpin(arena, data + 1));

    keel_os_thread_t destroyer;
    assert(keel_os_thread_start(&destroyer, dispose_arena, arena));
    /* If destroy waits for I/O, the join stalls before the kernel can finish. */
    keel_os_thread_join(destroyer);
    assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
    assert(data[0] == 0xa5 && *tail == 0xa5);
    assert(kova_arena_dma_unpin(arena, data));
    assert(!kova_arena_dma_unpin(arena, data));
    assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
    memset(data, 0x5a, bytes);
    assert(*tail == 0x5a);
    assert(kova_arena_dma_unpin(arena, tail));
    assert(!kova_arena_dma_unpin(arena, tail));
    keel_chunk_pool_reclaim_idle();
    assert(keel_global_chunk_pool_stats().checked_out == baseline);
}

static void exercise_orphaned_io(size_t bytes) {
    keel_chunk_pool_reclaim_idle();
    size_t baseline = keel_global_chunk_pool_stats().checked_out;
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
    keel_io_loop_t* loop = keel_io_loop_create_simulated();
    assert(arena && loop);
    keel_iobuf_t* buffer = keel_iobuf_alloc_arena(arena, bytes);
    assert(buffer);
    unsigned char* data = keel_iobuf_data(buffer);
    assert(data);
    data[bytes - 1] = 0xa5;

    keel_inflight_io_t* io = keel_io_submit_read(loop, -1, &buffer, 0);
    assert(io && !buffer);
    uint64_t id = keel_io_inflight_id(io);
    keel_io_cancel_inflight(io);
    assert(keel_io_orphan_count(loop) == 1 && keel_io_reap_orphans(loop) == 0);

    keel_os_thread_t destroyer;
    assert(keel_os_thread_start(&destroyer, dispose_arena, arena));
    keel_os_thread_join(destroyer);
    assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
    assert(data[bytes - 1] == 0xa5);
    data[bytes - 1] = 0x5a;
    assert(keel_io_sim_post_cqe(loop, id, (keel_io_result_t){bytes, KEEL_IO_OK}));
    assert(keel_io_reap_orphans(loop) == 1);
    assert(!keel_io_sim_post_cqe(loop, id, (keel_io_result_t){bytes, KEEL_IO_OK}));
    assert(keel_iobuf_live_count() == 0 && keel_io_loop_destroy(loop));
    keel_chunk_pool_reclaim_idle();
    assert(keel_global_chunk_pool_stats().checked_out == baseline);
}

int main(void) {
    keel_mem_set_sanitize(true);
    exercise_late_completion(4096);
    exercise_late_completion(2 * KEEL_CHUNK_SIZE + 17);
    exercise_orphaned_io(4096);
    exercise_orphaned_io(2 * KEEL_CHUNK_SIZE + 17);
    puts("Arena DMA reclaim passed for 64 KiB and oversized chunks");
    return 0;
}
