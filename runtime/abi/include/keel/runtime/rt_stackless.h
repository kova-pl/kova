#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Tier 4 stackless execution uses LLVM switched-resume coroutines. The
 * per-task segmented bump slab is independent of the scheduler. */
#define KEEL_ASYNC_FRAME_INITIAL (512u)
#define KEEL_ASYNC_FRAME_LIMIT (512u * 1024u)
#define KEEL_SL_PENDING 1

/* Logical async backtrace record. The coroutine frame owns one of
 * these; CoroSplit promotes it into the coroutine frame automatically. */
typedef struct keel_async_frame_hdr {
    struct keel_async_frame_hdr* parent;
    const char* fn_name;
    uint32_t suspend_point;
    uint32_t frame_size;
} keel_async_frame_hdr_t;

typedef struct keel_async_slab_chunk {
    struct keel_async_slab_chunk* prev;
    size_t capacity;
    size_t used;
} keel_async_slab_chunk_t;

typedef struct keel_async_slab {
    keel_async_slab_chunk_t* current;
    size_t limit;
    size_t live;
    size_t peak;
} keel_async_slab_t;

typedef struct keel_sl_sched keel_sl_sched_t;

/* LLVM switched-resume ABI: the entry returns the coroutine handle. The first
 * two words of that handle are { resume, destroy }. */
typedef void* (*keel_sl_entry_fn_t)(void* arg);
typedef void (*keel_sl_resume_fn_t)(void* handle);
typedef void (*keel_sl_destroy_fn_t)(void* handle);

typedef struct keel_sl_stats {
    int64_t spawned;
    int64_t completed;
    int64_t active;
    int64_t suspends;
    int64_t frame_bytes_live;
    int64_t frame_bytes_peak;
    int64_t stackful_fallbacks;
} keel_sl_stats_t;

/* Per-task segmented bump slab. Initial chunk 512 B, then 1 KiB, 2 KiB, ...
 * up to the configured limit. Alloc/free are O(1) bump operations. */
void keel_async_slab_init(keel_async_slab_t* slab, size_t limit);
void keel_async_slab_destroy(keel_async_slab_t* slab);
void* keel_async_slab_alloc(keel_async_slab_t* slab, size_t bytes);
void keel_async_slab_free(keel_async_slab_t* slab, void* ptr, size_t bytes);

/* Current-task frame allocation. Falls back to malloc/free outside a
 * stackless task so generated code can be linked in either mode. */
void* keel_async_frame_alloc(size_t bytes);
void keel_async_frame_free(void* ptr, size_t bytes);

void keel_async_frame_push(keel_async_frame_hdr_t* hdr, const char* fn_name, uint32_t frame_size);
void keel_async_frame_set_point(keel_async_frame_hdr_t* hdr, uint32_t point);
void keel_async_frame_pop(keel_async_frame_hdr_t* hdr);
/* Formats "leaf@suspend#2 -> mid@suspend#1 -> root" and returns the length. */
size_t keel_async_backtrace_format(char* out, size_t capacity);

#if defined(__wasm__) && defined(KEEL_RT_WASM_INTERNAL)
/* Transfer the current backtrace chain at a host suspension boundary. */
keel_async_frame_hdr_t* keel_wasm_swap_frame_head(keel_async_frame_hdr_t* head);
#endif

#if !defined(__wasm__)
/* Stackless scheduler. Isolated mode runs detached OS worker threads; local
 * mode is driven only by the creating thread through wait_idle/destroy. */
keel_sl_sched_t* keel_sl_sched_create(size_t num_workers, size_t max_tasks);
keel_sl_sched_t* keel_sl_sched_create_local(size_t max_tasks);
void keel_sl_sched_destroy(keel_sl_sched_t* sched);
int32_t keel_sl_sched_spawn(keel_sl_sched_t* sched, keel_sl_entry_fn_t entry, void* arg);
/* Zero max_tasks means unlimited. A zero deadline waits indefinitely. */
int32_t keel_sl_sched_wait_idle(keel_sl_sched_t* sched, int64_t deadline_ns);
keel_sl_stats_t keel_sl_sched_stats(keel_sl_sched_t* sched);

/* Primitive stackless suspension operations, called from lowered functions. */
void keel_sl_pin_current(void);
int32_t keel_sl_yield_arm(void);
int32_t keel_sl_sleep_try(int64_t ns);
int32_t keel_sl_sleep_arm(int64_t ns);
int32_t keel_sl_chan_recv_try(int64_t channel, int64_t slot);
int32_t keel_sl_chan_recv_arm(int64_t channel, int64_t slot);
int32_t keel_sl_chan_send_try(int64_t channel, int64_t value);
int32_t keel_sl_chan_send_arm(int64_t channel, int64_t value);
int64_t keel_sl_last_status(void);
#endif

/* Switched-resume stepping helpers. step returns non-zero while the coroutine
 * is still suspended; destroy runs the coroutine cleanup/free path. */
int32_t keel_sl_coro_step(void* handle);
void keel_sl_coro_destroy(void* handle);

keel_sl_stats_t keel_sl_global_stats(void);
void keel_sl_record_stackful_fallback(void);

#ifdef __cplusplus
}
#endif
