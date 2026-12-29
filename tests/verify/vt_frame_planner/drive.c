// Link directly with the Kova object to access its hidden stackless initializer.
#include "rt_stackless_internal.h"
#include <assert.h>
#include <inttypes.h>
#include <stdio.h>

extern keel_coro_frame_hdr_t *kova_fn_vt_owned__observe$sl_init(
    keel_task_ctx_t *, int64_t *, int64_t *);

// arena.live counts chunk capacity, including unused space.
static size_t used(const keel_task_ctx_t *ctx) {
    size_t bytes = 0;
    for (const keel_async_slab_chunk_t *c = ctx->arena.current; c; c = c->prev)
        bytes += c->used;
    return bytes;
}

static void snapshot(int64_t result, const int64_t *counts) {
    printf("%" PRId64, result);
    for (int i = 0; i <= 80; ++i) printf(" %" PRId64, counts[i]);
    puts("");
}

int main(void) {
    // Replay from entry for each cancellation, then let one run complete.
    for (int stop = 0; stop <= YIELDS + 1; ++stop) {
        int64_t counts[81] = {0}, result = -1;
        keel_task_ctx_t *ctx = keel_task_ctx_create(0);
        assert(ctx);
        keel_task_ctx_t *prev = keel_sl_swap_ctx(ctx);
        keel_coro_frame_hdr_t *root = kova_fn_vt_owned__observe$sl_init(ctx, counts, &result);
        assert(root);
        size_t root_bytes = used(ctx);
        assert(root_bytes == root->async_hdr.frame_size);
        for (int i = 0; i < stop; ++i) {
            int status = keel_sl_trampoline_run(ctx);
            if (i == YIELDS) {
                assert(status == KEEL_POLL_READY);
            } else {
                assert(status == KEEL_POLL_PENDING && ctx->park_kind == KEEL_SL_PARK_YIELD);
                // Only the root and runtime yield frame may occupy the arena,
                // even when the yield occurs inside an embedded child.
                assert(used(ctx) == root_bytes + ctx->active_frame->async_hdr.frame_size);
                keel_sl_park_clear(ctx);
            }
        }
        snapshot(result, counts);
        int status = keel_sl_trampoline_cancel(ctx);
        assert(status == KEEL_POLL_READY);
        assert(!ctx->active_frame && !ctx->frame_head && used(ctx) == 0);
        snapshot(result, counts);
        keel_sl_swap_ctx(prev);
        keel_task_ctx_free(ctx);
    }
}
