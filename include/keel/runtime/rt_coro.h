#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_CORO_STACK_SIZE (512ULL * 1024ULL)
#define KEEL_CORO_GUARD_SIZE 4096ULL

typedef enum {
    KEEL_CONC_LOCAL = 0,
    KEEL_CONC_ISOLATED = 1,
    KEEL_CONC_SHARED_SYNC = 2,
} keel_conc_mode_t;

typedef enum {
    KEEL_SPAWN_OK = 0,
    KEEL_SPAWN_OVERLOADED = 1,
    KEEL_SPAWN_SHUTTING_DOWN = 2,
} keel_spawn_err_t;

typedef void (*keel_coro_fn_t)(void* arg);

typedef struct keel_coro_ctx {
    void* rsp;
    void* rbx;
    void* rbp;
    void* r12;
    void* r13;
    void* r14;
    void* r15;
} keel_coro_ctx_t;

typedef struct keel_coro {
    keel_coro_ctx_t ctx;
    void* stack_base;      // mmap base (first 4KB is PROT_NONE guard page)
    size_t stack_size;
    keel_coro_fn_t fn;
    void* arg;
    bool finished;
} keel_coro_t;

typedef struct {
    keel_conc_mode_t mode;
    size_t max_tasks;
    size_t active_tasks;
    bool shutting_down;
    keel_coro_t* queue[256];
    size_t q_head;
    size_t q_tail;
    size_t q_count;
} keel_task_mgr_t;

void keel_task_mgr_init(keel_task_mgr_t* mgr, keel_conc_mode_t mode, size_t max_tasks);
keel_spawn_err_t keel_task_mgr_spawn(keel_task_mgr_t* mgr, keel_coro_fn_t fn, void* arg);
void keel_task_mgr_run_all(keel_task_mgr_t* mgr);
void keel_task_mgr_shutdown(keel_task_mgr_t* mgr);
void keel_coro_yield(void);

// Bounded Channel[i64]
typedef struct {
    int64_t* buf;
    size_t cap;
    size_t head;
    size_t tail;
    size_t count;
} keel_chan_i64_t;

void keel_chan_i64_init(keel_chan_i64_t* ch, size_t cap);
void keel_chan_i64_free(keel_chan_i64_t* ch);
bool keel_chan_i64_try_send(keel_chan_i64_t* ch, int64_t val);
bool keel_chan_i64_try_recv(keel_chan_i64_t* ch, int64_t* out);

#ifdef __cplusplus
}
#endif
