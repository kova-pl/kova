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

static void exercise_borrow_detached_sibling(bool ordinary_first) {
    keel_chunk_pool_reclaim_idle();
    size_t baseline = keel_global_chunk_pool_stats().checked_out;
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
    assert(arena);
    keel_managed_ref_t first = keel_chunk_mgr_alloc(arena, 64);
    keel_managed_ref_t sibling = keel_chunk_mgr_alloc(arena, 64);
    assert(first.ptr && sibling.ptr);
    assert(keel_chunk_from_ptr(first.ptr) == keel_chunk_from_ptr(sibling.ptr));
    memset(first.ptr, 0x51, 64);
    memset(sibling.ptr, 0xa5, 64);
    assert(keel_borrow_read_begin_ref(first));
    /* Three ordinary allocations advance current without creating an
     * oversized chunk. The borrowed chunk is absent from available. */
    keel_managed_ref_t grown = {0};
    for (unsigned i = 0; i < 3; ++i) {
        grown = keel_chunk_mgr_alloc(arena, 24 * 1024);
        assert(grown.ptr);
    }
    assert(keel_chunk_from_ptr(grown.ptr) != keel_chunk_from_ptr(sibling.ptr));
    keel_chunk_mgr_t* other = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    assert(other && !kova_arena_dma_pin(other, sibling.ptr));
    keel_chunk_mgr_dispose(other);
    assert(kova_arena_dma_pin(arena, sibling.ptr));
    assert(keel_chunk_mgr_stats(arena).active_borrows == 2);
    keel_chunk_mgr_dispose(arena);
    assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
    if (ordinary_first) {
        keel_borrow_read_end(first.ptr);
        assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
        assert(((unsigned char*)sibling.ptr)[63] == 0xa5);
        assert(kova_arena_dma_unpin(arena, sibling.ptr));
    } else {
        assert(kova_arena_dma_unpin(arena, sibling.ptr));
        assert(keel_global_chunk_pool_stats().checked_out == baseline + 1);
        assert(((unsigned char*)first.ptr)[63] == 0x51);
        keel_borrow_read_end(first.ptr);
    }
    keel_chunk_pool_reclaim_idle();
    assert(keel_global_chunk_pool_stats().checked_out == baseline);
}

typedef struct {
    keel_os_mutex_t mutex;
    keel_os_cond_t changed;
    unsigned ready;
    bool start;
    bool dispose;
    keel_chunk_mgr_t* arena;
    unsigned char* data;
    size_t bytes;
} destroy_unpin_race_t;

static void await_race_start(destroy_unpin_race_t* race) {
    keel_os_mutex_lock(&race->mutex);
    ++race->ready;
    keel_os_cond_broadcast(&race->changed);
    while (!race->start) keel_os_cond_wait(&race->changed, &race->mutex, 0);
    keel_os_mutex_unlock(&race->mutex);
}

static void race_destroy(void* arg) {
    destroy_unpin_race_t* race = arg;
    await_race_start(race);
    if (race->dispose) keel_chunk_mgr_dispose(race->arena);
    else keel_chunk_mgr_destroy(race->arena);
    keel_chunk_pool_reclaim_idle();
}

static void race_final_unpin(void* arg) {
    destroy_unpin_race_t* race = arg;
    await_race_start(race);
    assert(race->data[0] == 0xa5 && race->data[race->bytes - 1] == 0xa5);
    race->data[race->bytes - 1] = 0x5a;
    assert(kova_arena_dma_unpin(race->arena, race->data));
    keel_chunk_pool_reclaim_idle();
}

static void exercise_concurrent_destroy_unpin(size_t bytes, bool dispose) {
    for (unsigned iteration = 0; iteration < 128; ++iteration) {
        keel_chunk_pool_reclaim_idle();
        size_t baseline = keel_global_chunk_pool_stats().checked_out;
        destroy_unpin_race_t race = {0};
        assert(keel_os_mutex_init(&race.mutex));
        assert(keel_os_cond_init(&race.changed));
        race.dispose = dispose;
        race.arena = keel_chunk_mgr_create(4 * KEEL_CHUNK_SIZE);
        race.bytes = bytes;
        assert(race.arena);
        race.data = keel_chunk_mgr_alloc_bytes(race.arena, bytes);
        assert(race.data);
        memset(race.data, 0xa5, bytes);
        assert(kova_arena_dma_pin(race.arena, race.data));
        keel_os_thread_t destroyer, unpinner;
        assert(keel_os_thread_start(&destroyer, race_destroy, &race));
        assert(keel_os_thread_start(&unpinner, race_final_unpin, &race));
        keel_os_mutex_lock(&race.mutex);
        while (race.ready != 2) keel_os_cond_wait(&race.changed, &race.mutex, 0);
        race.start = true;
        keel_os_cond_broadcast(&race.changed);
        keel_os_mutex_unlock(&race.mutex);
        /* Both workers are released together; neither is joined before the
         * competing operation starts, including the final pin release. */
        keel_os_thread_join(destroyer);
        keel_os_thread_join(unpinner);
        if (!dispose) keel_chunk_mgr_dispose(race.arena);
        keel_os_cond_destroy(&race.changed);
        keel_os_mutex_destroy(&race.mutex);
        keel_chunk_pool_reclaim_idle();
        assert(keel_global_chunk_pool_stats().checked_out == baseline);
    }
}

int main(void) {
    keel_mem_set_sanitize(true);
    exercise_late_completion(4096);
    exercise_late_completion(2 * KEEL_CHUNK_SIZE + 17);
    exercise_orphaned_io(4096);
    exercise_orphaned_io(2 * KEEL_CHUNK_SIZE + 17);
    exercise_borrow_detached_sibling(true);
    exercise_borrow_detached_sibling(false);
    exercise_concurrent_destroy_unpin(4096, false);
    exercise_concurrent_destroy_unpin(2 * KEEL_CHUNK_SIZE + 17, false);
    exercise_concurrent_destroy_unpin(4096, true);
    exercise_concurrent_destroy_unpin(2 * KEEL_CHUNK_SIZE + 17, true);
    puts("Arena DMA reclaim passed for 64 KiB and oversized chunks");
    puts("Ordinary-borrow detached siblings passed in both release orders");
    puts("512 concurrent destroy/dispose and final DMA unpin races passed");
    return 0;
}
