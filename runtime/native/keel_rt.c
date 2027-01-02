/* verify_cmd: cmake --build /tmp/build-686-macos --target kova && python3 scripts/run_std_units.py /tmp/build-686-macos/kova */
#include "kova/runtime/rt_core.h"
#include "kova/runtime/rt_debug.h"
#include "kova/runtime/rt_host_os.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_types.h"
#include "rt_lightlock.h"
#include "rt_mem_handle.h"

#if !defined(KEEL_WASM_MINIMAL)
#include "kova/runtime/rt_test.h"
#include "rt_stackless_internal.h"
#endif
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
#include "kova/runtime/rt_perf_counters.h"
#include "rt_mem_internal.h"
bool keel_debug_crash_output_requested(void);
void keel_debug_wait_crash_packet(void);
void keel_debug_dump_fatal_trap(const keel_fatal_packet_t* fatal,
                               const keel_fatal_trap_summary_t* summary);
#endif

#include <limits.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#if defined(_WIN32)
#include <direct.h>
#include <wchar.h>
#include "rt_windows_utf8.h"
#if defined(_MSC_VER)
#include <intrin.h>
#endif
#else
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

static keel_domain_t g_default_domain;
static _Atomic bool g_default_domain_booted;
static atomic_flag g_default_domain_gate = ATOMIC_FLAG_INIT;

void keel_trap(const char* msg);

static void destroy_runtime_roots(keel_domain_t* domain, keel_shutdown_phase_t phase, void* ctx);

static void keel_lock_default_domain(void) {
    while (atomic_flag_test_and_set_explicit(&g_default_domain_gate, memory_order_acquire)) {}
}

void keel_rt_domain_boot(void) {
#if !defined(_WIN32) && !defined(KEEL_WASM_MINIMAL)
    /* Standalone programs must receive EPIPE from closed output pipes. */
    (void)signal(SIGPIPE, SIG_IGN);
#endif
    keel_lock_default_domain();
    if (!atomic_load_explicit(&g_default_domain_booted, memory_order_relaxed)) {
#if defined(KOVA_HOT_RELOAD) && !defined(_WIN32) && !defined(KEEL_WASM_MINIMAL)
        extern void kova_hp_auto_bootstrap(void);
        kova_hp_auto_bootstrap();
#endif
#if !defined(KEEL_WASM_MINIMAL)
        keel_alloc_track_start_from_env();
#endif
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
        keel_perf_counters_start_from_env();
        (void)keel_debug_install_crash_handlers(NULL);
#endif
        keel_domain_boot(&g_default_domain, 1, 64LL * 1024LL * 1024LL, 0x9e3779b97f4a7c15ULL);
        if (!keel_domain_on_shutdown(&g_default_domain, KEEL_SHUTDOWN_DESTROY_ROOT_MEM,
                                     destroy_runtime_roots, NULL)) { fflush(NULL); abort(); }
        atomic_store_explicit(&g_default_domain_booted, true, memory_order_release);
    }
    atomic_flag_clear_explicit(&g_default_domain_gate, memory_order_release);
}

#if !defined(KEEL_WASM_MINIMAL)
bool keel_rt_on_flush(keel_shutdown_fn fn, void* ctx) {
    return keel_domain_on_shutdown(&g_default_domain, KEEL_SHUTDOWN_FLUSH_TRACE, fn, ctx);
}
#endif

void keel_rt_domain_shutdown(void) {
    keel_lock_default_domain();
    if (atomic_load_explicit(&g_default_domain_booted, memory_order_relaxed)) {
        keel_domain_shutdown(&g_default_domain);
        atomic_store_explicit(&g_default_domain_booted, false, memory_order_release);
    } else {
        destroy_runtime_roots(NULL, KEEL_SHUTDOWN_DESTROY_ROOT_MEM, NULL);
    }
    atomic_flag_clear_explicit(&g_default_domain_gate, memory_order_release);
}

static void keel_trap_write(const char* text, size_t len) {
#if defined(_WIN32)
    DWORD written;
    WriteFile(GetStdHandle(STD_ERROR_HANDLE), text, (DWORD)len, &written, NULL);
#else
    while (len != 0) {
        ssize_t written = write(STDERR_FILENO, text, len);
        if (written <= 0) return;
        text += written;
        len -= (size_t)written;
    }
#endif
}

/* ErrorManager trap isolation */
static KEEL_THREAD_LOCAL keel_scope_stacks_t g_tls_scopes;
static KEEL_THREAD_LOCAL keel_cleanup_node_t* g_tls_cleanup_top;
static KEEL_THREAD_LOCAL keel_isolation_state_t g_tls_isolation;
static KEEL_THREAD_LOCAL keel_cleanup_node_t* g_tls_ffi_cleanup_floor;

/* Cleanup, evidence and isolation follow a task across carriers in compact builds too. */
static keel_cleanup_node_t** cleanup_slot(void) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) return &sl_ctx->cleanup_top;
#endif
    keel_exec_rec_t* exec = keel_carrier_bound();
    return exec ? keel_carrier_cleanup_slot(exec) : &g_tls_cleanup_top;
}

keel_cleanup_node_t* keel_cleanup_top(void) { return *cleanup_slot(); }

void keel_cleanup_push(keel_cleanup_node_t* node, keel_cleanup_kind_t kind, keel_cleanup_fn_t fn, void* ctx) {
    keel_cleanup_node_t** slot = cleanup_slot();
    keel_cleanup_node_t* prev = *slot;
    *node = (keel_cleanup_node_t){prev, fn, ctx, kind, 1};
    *slot = node;
#if !defined(KEEL_WASM_MINIMAL)
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx && sl_ctx->active_frame) {
        keel_task_ctx_record_frame_cleanup(sl_ctx, prev);
    }
#endif
}

void keel_cleanup_register_owned(keel_cleanup_node_t* node, keel_cleanup_fn_t fn, void* owner) {
    keel_cleanup_push(node, KEEL_CLEANUP_KIND_USING, fn, owner);
}

void keel_cleanup_disarm(keel_cleanup_node_t* node) { node->armed = 0; }

enum { KEEL_ISOLATION_DETACHED_CAPACITY = 64 };

typedef struct keel_detached_cleanup_block {
    struct keel_detached_cleanup_block* next;
    size_t count;
    uintptr_t nodes[KEEL_ISOLATION_DETACHED_CAPACITY];
} keel_detached_cleanup_block_t;

typedef struct keel_isolation_frame {
    struct keel_isolation_frame* prev;
    keel_cleanup_node_t cleanup_mark;
    keel_chunk_mgr_t* mem_mgr;
    uintptr_t mem_ledger;
    keel_cancel_shield_state_t shield;
    keel_trap_handler_fn on_trap;
    keel_trap_decide_fn decide;
    void* handler_ctx;
    keel_trap_info_t* trap_out;
    keel_trap_unwind_fn unwind;
    keel_cleanup_node_t* cleanup_floor;
    bool has_cleanup_mark;
    uintptr_t detached_nodes[KEEL_ISOLATION_DETACHED_CAPACITY];
    size_t detached_count;
    keel_detached_cleanup_block_t* detached_overflow;
    bool trapped;
    keel_trap_regs_t regs;
#if defined(_WIN32)
    volatile bool recovering;
#endif
} keel_isolation_frame_t;

static bool remember_detached_cleanup(keel_isolation_frame_t* frame, uintptr_t address) {
    if (frame->detached_count < KEEL_ISOLATION_DETACHED_CAPACITY) {
        frame->detached_nodes[frame->detached_count++] = address;
        return true;
    }
    keel_detached_cleanup_block_t* block = frame->detached_overflow;
    if (!block || block->count == KEEL_ISOLATION_DETACHED_CAPACITY) {
        block = malloc(sizeof(*block));
        if (!block) return false;
        block->next = frame->detached_overflow;
        block->count = 0;
        frame->detached_overflow = block;
    }
    block->nodes[block->count++] = address;
    return true;
}

static void free_detached_cleanup_blocks(keel_isolation_frame_t* frame) {
    while (frame->detached_overflow) {
        keel_detached_cleanup_block_t* block = frame->detached_overflow;
        frame->detached_overflow = block->next;
        free(block);
    }
}

static bool cleanup_unwind_to(keel_cleanup_node_t* target_top, keel_cleanup_reason_t reason,
                              keel_isolation_frame_t* unwind_frame) {
    bool tracked = true;
    keel_cleanup_node_t** slot = cleanup_slot();
    while (*slot != target_top) {
        keel_cleanup_node_t* node = *slot;
        if (!node) keel_rt_fatal_trap("cleanup mark is outside the current chain");
        const keel_cleanup_node_t detached = *node;
        *slot = detached.prev;
        node->armed = 0;
        /* The callback may release the node's storage before its owner unwinds. */
        if (unwind_frame && tracked) tracked = remember_detached_cleanup(unwind_frame, (uintptr_t)node);
        if (detached.armed && detached.fn &&
            (detached.kind != KEEL_CLEANUP_KIND_ERRDEFER || reason != KEEL_CLEANUP_NORMAL)) {
            detached.fn(detached.ctx, reason);
        }
    }
    return tracked;
}

void keel_cleanup_unwind_to(keel_cleanup_node_t* target_top, keel_cleanup_reason_t reason) {
    cleanup_unwind_to(target_top, reason, NULL);
}

bool keel_cleanup_try_remove(keel_cleanup_node_t* node) {
    keel_cleanup_node_t** link = cleanup_slot();
    while (*link && *link != node) link = &(*link)->prev;
    if (!*link) return false;
    *link = node->prev;
    node->armed = 0;
    return true;
}

void keel_cleanup_remove(keel_cleanup_node_t* node) {
    if (!keel_cleanup_try_remove(node)) keel_rt_fatal_trap("cleanup node is outside the current chain");
}

static keel_scope_stacks_t* current_scopes(void) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) return keel_task_ctx_scopes(sl_ctx);
#endif
    keel_exec_rec_t* exec = keel_carrier_bound();
    return exec ? keel_carrier_scopes(exec) : &g_tls_scopes;
}

static const keel_isolation_state_t* current_isolation_state_ro(void) {
    static const keel_isolation_state_t g_empty_isolation = {0};
#if !defined(KEEL_WASM_MINIMAL)
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) {
        const keel_isolation_state_t* iso = keel_task_ctx_isolation_ro(sl_ctx);
        return iso ? iso : &g_empty_isolation;
    }
#endif
    keel_exec_rec_t* exec = keel_carrier_bound();
    return exec ? keel_carrier_isolation(exec) : &g_tls_isolation;
}

static keel_isolation_state_t* current_isolation_state(void) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_task_ctx_t* sl_ctx = keel_sl_current_ctx();
    if (sl_ctx) return keel_task_ctx_isolation(sl_ctx);
#endif
    keel_exec_rec_t* exec = keel_carrier_bound();
    return exec ? keel_carrier_isolation(exec) : &g_tls_isolation;
}

static bool forget_detached_cleanup(uintptr_t* nodes, size_t* count, uintptr_t address) {
    bool found = false;
    for (size_t i = 0; i < *count;) {
        if (nodes[i] == address) {
            nodes[i] = nodes[--*count];
            found = true;
        } else {
            ++i;
        }
    }
    return found;
}

void keel_cleanup_pop(keel_cleanup_node_t* node) {
    keel_cleanup_node_t** slot = cleanup_slot();
    if (node && *slot == node) {
        *slot = node->prev;
        node->armed = 0;
        return;
    }
    keel_isolation_frame_t* frame = current_isolation_state_ro()->isolation_top;
    if (node && frame && frame->trapped) {
        const uintptr_t address = (uintptr_t)node;
        bool found = forget_detached_cleanup(frame->detached_nodes, &frame->detached_count, address);
        for (keel_detached_cleanup_block_t* block = frame->detached_overflow; block; block = block->next) {
            if (forget_detached_cleanup(block->nodes, &block->count, address)) found = true;
        }
        if (found) {
            /* Reused storage can also name a live node, which must pop in order. */
            for (const keel_cleanup_node_t* live = *slot; live; live = live->prev) {
                if (live == node) keel_rt_fatal_trap("cleanup pop out of order");
            }
            return;
        }
    }
    keel_rt_fatal_trap("cleanup pop out of order");
}

const char* keel_rt_last_trap_message(void) { return current_isolation_state_ro()->last_trap; }

static void remember_trap_message(keel_isolation_state_t* state, const char* msg) {
    const char* text = msg ? msg : "unknown trap";
    size_t size = 0;
    while (size + 1 < sizeof(state->last_trap) && text[size]) ++size;
    memmove(state->last_trap, text, size);
    state->last_trap[size] = '\0';
}

void keel_trap_info_clear(keel_isolation_state_t* state) {
    if (!state) return;
    state->last_trap[0] = '\0';
}

bool keel_trap_policy_active(void) { return current_isolation_state_ro()->in_trap_handler; }
bool keel_trap_unwinding(void) { const keel_isolation_state_t* s = current_isolation_state_ro(); return s->unwinding_trap || (s->isolation_top && s->isolation_top->trapped); }

#if defined(_WIN32)
#if defined(_MSC_VER)
__declspec(noinline)
#else
__attribute__((noinline))
#endif
#endif
static keel_cleanup_node_t* enclosing_cleanup_floor(keel_isolation_frame_t* prev,
                                                    keel_cleanup_node_t* extra_floor) {
    keel_cleanup_node_t* iso_floor = NULL;
    for (keel_isolation_frame_t* p = prev; p; p = p->prev) {
        keel_cleanup_node_t* candidate = p->has_cleanup_mark ? &p->cleanup_mark : p->cleanup_floor;
        if (!candidate) continue;
        iso_floor = candidate;
        break;
    }
    if (!iso_floor && !extra_floor) return NULL;
    for (keel_cleanup_node_t* n = *cleanup_slot(); n; n = n->prev) {
        if (n == iso_floor || n == extra_floor) return n;
    }
    return NULL;
}

static bool isolate_call(keel_isolated_fn fn, void* arg, keel_trap_handler_fn legacy,
                         keel_trap_decide_fn decide, void* ctx, int64_t* volatile result_out,
                         keel_trap_info_t* trap_out, keel_trap_unwind_fn unwind,
                         bool push_cleanup_mark, keel_cleanup_node_t* cleanup_floor) {
    if (result_out) *result_out = 0;
    if (trap_out) *trap_out = (keel_trap_info_t){0};
    if (!fn) return true;
    keel_isolation_state_t* volatile state = current_isolation_state();
    keel_isolation_frame_t frame;
    frame.prev = state->isolation_top;
    frame.mem_mgr = keel_current_frame()->mem_mgr;
    frame.mem_ledger = keel_current_frame()->mem_ledger;
    frame.shield = keel_task_shield_state();
    frame.on_trap = legacy;
    frame.decide = decide;
    frame.handler_ctx = ctx;
    frame.trap_out = trap_out;
    frame.unwind = unwind;
    frame.cleanup_floor = push_cleanup_mark
        ? NULL
        : enclosing_cleanup_floor(frame.prev, cleanup_floor);
    frame.has_cleanup_mark = push_cleanup_mark;
    frame.detached_count = 0;
    frame.detached_overflow = NULL;
    frame.trapped = false;
    if (!unwind) {
#if defined(_WIN32)
        frame.recovering = false;
        keel_trap_save_regs(&frame.regs);
        /* After a restore, read only the recovery flag in the saved frame. */
        if (frame.recovering) return false;
#else
        if (keel_trap_save_regs(&frame.regs)) return false;
#endif
    }
    if (push_cleanup_mark) {
        keel_cleanup_push(&frame.cleanup_mark, KEEL_CLEANUP_KIND_DEFER, NULL, NULL);
    }
    state->isolation_top = &frame;
    int64_t result = fn(arg);
    state->isolation_top = frame.prev;
    if (push_cleanup_mark) {
        keel_cleanup_remove(&frame.cleanup_mark);
    }
    if (frame.trapped) {
        free_detached_cleanup_blocks(&frame);
        return false;
    }
    if (result_out) *result_out = result;
    return true;
}

bool keel_rt_isolate_call(keel_isolated_fn fn, void* arg,
                          keel_trap_decide_fn decide, void* decide_ctx,
                          int64_t* result_out, keel_trap_info_t* trap_out) {
    return isolate_call(fn, arg, NULL, decide, decide_ctx, result_out, trap_out, NULL, true, NULL);
}

/* Poll-safe isolation for stackless trampoline steps: does NOT inject a
 * temporary cleanup marker above surviving suspended guards, preserving LIFO
 * cleanup-pop order across polls while unwinding to `cleanup_floor` on trap. */
bool keel_rt_isolate_poll_step(keel_isolated_fn fn, void* arg,
                               keel_trap_decide_fn decide, void* decide_ctx,
                               int64_t* result_out, keel_trap_info_t* trap_out,
                               keel_cleanup_node_t* cleanup_floor) {
    return isolate_call(fn, arg, NULL, decide, decide_ctx, result_out, trap_out, NULL,
                        false, cleanup_floor);
}

bool keel_rt_isolate_call_unwind(keel_isolated_fn fn, void* arg, keel_trap_unwind_fn unwind) {
    if (!unwind) keel_rt_fatal_trap("missing trap unwind callback");
    return isolate_call(fn, arg, NULL, NULL, NULL, NULL, NULL, unwind, true, NULL);
}

int64_t keel_rt_trap_try_call(keel_isolated_fn fn, void* arg,
                             keel_trap_handler_fn on_trap, void* handler_ctx,
                             int64_t* volatile trapped_out) {
    if (trapped_out) *trapped_out = 0;
    int64_t result;
    bool ok = isolate_call(fn, arg, on_trap, NULL, handler_ctx, &result, NULL, NULL, true, NULL);
    if (!ok && trapped_out) *trapped_out = 1;
    return result;
}

void kova_rt_ffi_trap_enter(void* guard) {
    kova_ffi_trap_guard_t* g = (kova_ffi_trap_guard_t*)guard;
    const keel_isolation_state_t* state_ro = current_isolation_state_ro();
    keel_scope_stacks_t* scopes = current_scopes();
    g->saved_isolation_top = state_ro->isolation_top;
    g->saved_err_top = scopes->err_top;
    g->saved_cleanup_floor = g_tls_ffi_cleanup_floor;
    if (state_ro->isolation_top != NULL) {
        current_isolation_state()->isolation_top = NULL;
    }
    scopes->err_top = NULL;
    g_tls_ffi_cleanup_floor = *cleanup_slot();
}

void kova_rt_ffi_trap_exit(void* guard) {
    const kova_ffi_trap_guard_t* g = (const kova_ffi_trap_guard_t*)guard;
    keel_scope_stacks_t* scopes = current_scopes();
    if (g->saved_isolation_top != NULL || current_isolation_state_ro()->isolation_top != NULL) {
        current_isolation_state()->isolation_top = (keel_isolation_frame_t*)g->saved_isolation_top;
    }
    scopes->err_top = (keel_evidence_frame_t*)g->saved_err_top;
    g_tls_ffi_cleanup_floor = (keel_cleanup_node_t*)g->saved_cleanup_floor;
}

static uint64_t default_domain_id(void) {
    return atomic_load_explicit(&g_default_domain_booted, memory_order_acquire) ? 1 : 0;
}

#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
static void capture_trap_summary(keel_fatal_trap_summary_t* out, keel_trap_kind_t kind,
                                 bool holding_shared_lock) {
    const keel_cleanup_node_t* node = keel_cleanup_top();
    *out = (keel_fatal_trap_summary_t){
        .trap_kind = kind,
        .holding_shared_lock = holding_shared_lock,
        .cleanup_top_kind = node ? node->kind : KEEL_FATAL_TRAP_NO_CLEANUP,
    };
    /* This runs on the controlled path before unwinding the live chain. */
    for (; node && out->cleanup_depth < KEEL_FATAL_TRAP_MAX_CLEANUP_DEPTH; node = node->prev)
        ++out->cleanup_depth;
    keel_async_frame_hdr_t** head = keel_async_frame_slot();
    if (head && *head) out->async_site_id = (*head)->suspend_point;
}
#endif

static const char budget_trap_prefix[] = "MemManager budget exceeded";

static _Noreturn void fatal_trap(const char* kind, const char* text, const keel_trap_info_t* info,
                                 uint64_t domain_id, uint64_t task_id,
                                 const keel_fatal_trap_summary_t* summary) {
    bool recorded = info
        ? keel_rt_record_fatal_trap(kind, info, domain_id, task_id)
        : keel_rt_record_fatal_packet(kind, text, domain_id, task_id);
    if (recorded) {
        static const char prefix[] = "keel runtime trap: ";
        const keel_fatal_packet_t* packet = keel_rt_get_fatal_packet();
        fflush(NULL);
        keel_trap_write(prefix, sizeof(prefix) - 1);
        keel_trap_write(packet->message, strlen(packet->message));
        keel_trap_write("\n", 1);
        if (info && !strncmp(text, budget_trap_prefix, sizeof(budget_trap_prefix) - 1)) {
            for (uint32_t i = 0; i < info->pc_count && i < sizeof(info->pcs) / sizeof(info->pcs[0]); ++i) {
                char frame[64];
                snprintf(frame, sizeof(frame), "  #%u pc=0x%llx\n", (unsigned)i,
                         (unsigned long long)info->pcs[i]);
                keel_trap_write(frame, strlen(frame));
            }
        }
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
        if (keel_debug_crash_output_requested()) {
            keel_fatal_trap_summary_t current;
            if (!summary) {
                capture_trap_summary(&current, packet->trap_kind,
                                     keel_current_frame()->shared_write_lock_depth > 0);
                summary = &current;
            }
            keel_debug_dump_fatal_trap(packet, summary);
        }
#else
        (void)summary;
#endif
        keel_rt_mark_fatal_emitted();
    } else {
        keel_rt_wait_fatal_emitted();
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
        keel_debug_wait_crash_packet();
#endif
    }
    fflush(NULL);
    _Exit(101);
}

void keel_rt_fatal_trap(const char* msg) {
    fatal_trap("RuntimeTrap", msg ? msg : "unknown trap", NULL, default_domain_id(), 0, NULL);
}

static const char* trap_kind_name(keel_trap_kind_t kind) {
    switch (kind) {
        case KEEL_TRAP_KIND_RUNTIME: return "RuntimeTrap";
        case KEEL_TRAP_KIND_QUOTA_EXCEEDED: return "QuotaExceeded";
        case KEEL_TRAP_KIND_BOUNDS_OUT_OF_RANGE: return "BoundsOutOfRange";
        case KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW: return "ArithmeticOverflow";
        case KEEL_TRAP_KIND_DIV_BY_ZERO: return "DivByZero";
        case KEEL_TRAP_KIND_POISONED_LOCK: return "PoisonedLock";
        case KEEL_TRAP_KIND_REENTRANT_ITER: return "ReentrantIter";
        case KEEL_TRAP_KIND_ISLAND_VIOLATION: return "IslandViolation";
        case KEEL_TRAP_KIND_EXPLICIT_PANIC: return "ExplicitPanic";
    }
    return "RuntimeTrap";
}

static keel_trap_decision_t decide_trap(keel_isolation_state_t* state,
                                       const keel_trap_info_t* info) {
    keel_isolation_frame_t* target = state->isolation_top;
    keel_trap_handler_fn legacy = target ? target->on_trap : NULL;
    keel_trap_decide_fn decide = target ? target->decide : NULL;
    void* ctx = target ? target->handler_ctx : NULL;
    keel_evidence_frame_t* evidence = current_scopes()->err_top;
    if (evidence) {
        keel_error_manager_t* manager = evidence->payload;
        legacy = NULL;
        decide = manager ? manager->decide : NULL;
        ctx = manager ? manager->ctx : NULL;
    }
    keel_trap_decision_t decision = KEEL_TRAP_DECISION_ISOLATE_TASK;
    state->in_trap_handler = true;
    if (decide) {
        decision = decide(ctx, info, info->holding_shared_lock);
    } else if (legacy) {
        int64_t action = legacy(ctx, trap_kind_name(info->kind), info->message,
                                info->holding_shared_lock);
        if (action != KEEL_TRAP_ISOLATE_TASK) decision = KEEL_TRAP_DECISION_POISON_AND_ABORT;
    }
    state->in_trap_handler = false;
    return info->holding_shared_lock ? KEEL_TRAP_DECISION_POISON_AND_ABORT : decision;
}

static keel_cleanup_node_t* active_ffi_cleanup_floor(void) {
    keel_cleanup_node_t* floor = g_tls_ffi_cleanup_floor;
    if (!floor) return NULL;
    for (keel_cleanup_node_t* node = *cleanup_slot(); node; node = node->prev) {
        if (node == floor) return floor;
    }
    return NULL;
}

static _Noreturn void raise_trap_info(keel_trap_info_t info) {
    keel_isolation_state_t* state = current_isolation_state();
    keel_fatal_trap_summary_t summary = {0};
    if (state->in_trap_handler || state->unwinding_trap || (state->isolation_top && state->isolation_top->trapped)) {
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
        if (keel_debug_crash_output_requested())
            capture_trap_summary(&summary, info.kind, info.holding_shared_lock);
#endif
        fatal_trap(trap_kind_name(info.kind), info.message, &info, default_domain_id(), 0, &summary);
    }

    const keel_context_frame_t* context = keel_current_frame();
    uint64_t domain_id = context->domain ? context->domain->domain_id : default_domain_id();
    uint64_t task_id = (uintptr_t)keel_carrier_bound();
    /* Policy may replace storage backing text. Save recovery data first,
       while still passing the full, untruncated message to the policy. */
    remember_trap_message(state, info.message);
    keel_trap_decision_t decision = decide_trap(state, &info);
    keel_isolation_frame_t* target = state->isolation_top;
    bool recover = target && decision == KEEL_TRAP_DECISION_ISOLATE_TASK;
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    if (!recover && keel_debug_crash_output_requested())
        capture_trap_summary(&summary, info.kind, info.holding_shared_lock);
#endif
    info.message = state->last_trap;

    keel_cleanup_node_t* ffi_floor = recover ? NULL : active_ffi_cleanup_floor();
    keel_cleanup_node_t* unwind_floor = recover
        ? (target->has_cleanup_mark ? &target->cleanup_mark : target->cleanup_floor)
        : ffi_floor;
    state->unwinding_trap = true;
    const bool tracked = cleanup_unwind_to(
        unwind_floor, KEEL_CLEANUP_TRAP,
        recover && target->unwind ? target : NULL);
    if (!tracked) {
        /* Language destructors need exact identities. Finish runtime rollback before exiting. */
        free_detached_cleanup_blocks(target);
        keel_cleanup_unwind_to(active_ffi_cleanup_floor(), KEEL_CLEANUP_TRAP);
        keel_rt_fatal_trap("out of memory tracking detached cleanup nodes");
    }
    state->unwinding_trap = false;
    if (recover) {
        keel_current_frame()->mem_mgr = target->mem_mgr;
        keel_current_frame()->mem_ledger = target->mem_ledger;
        keel_task_restore_shield(target->shield);
        if (target->trap_out) *target->trap_out = info;
        if (target->unwind) {
            /* Keep the boundary installed while callback destructors run. */
            target->trapped = true;
            target->unwind();
            keel_rt_fatal_trap("trap unwind callback returned");
        }
        state->isolation_top = target->prev;
        if (target->has_cleanup_mark) {
            keel_cleanup_pop(&target->cleanup_mark);
        }
#if defined(_WIN32)
        target->recovering = true;
#endif
        keel_trap_restore_regs(&target->regs);
    }
    fatal_trap(trap_kind_name(info.kind), info.message, &info, domain_id, task_id, &summary);
}

void keel_trap_with_kind(keel_trap_kind_t kind, const char* msg) {
    keel_trap_info_t info = {
        .kind = kind,
        .message = msg ? msg : "unknown trap",
        .holding_shared_lock = keel_current_frame()->shared_write_lock_depth > 0,
    };
#if defined(__GNUC__) || defined(__clang__)
    keel_trap_capture_pcs(&info, (uintptr_t)__builtin_frame_address(0),
                          (uintptr_t)__builtin_return_address(0));
#elif defined(_MSC_VER)
    keel_trap_capture_pcs(&info, 0, (uintptr_t)_ReturnAddress());
#endif
    raise_trap_info(info);
}

void keel_trap_rethrow(const keel_trap_info_t* info) {
    if (!info) keel_rt_fatal_trap("missing trap info for rethrow");
    raise_trap_info(*info);
}

void keel_trap(const char* msg) { keel_trap_with_kind(KEEL_TRAP_KIND_RUNTIME, msg); }
void keel_println(const char* s) { puts(s ? s : ""); }
void keel_print_str(const char* s) { fputs(s ? s : "", stdout); }
void keel_print_i64(int64_t v) { printf("%lld\n", (long long)v); }
void keel_print_f64(double v) { printf("%g\n", v); }
void keel_print_bool(bool b) { puts(b ? "true" : "false"); }

static _Thread_local char g_keel_current_test_name[128];

void keel_test_set_current(const char* name) {
    if (name && name[0]) {
        snprintf(g_keel_current_test_name, sizeof(g_keel_current_test_name), "%s", name);
    } else {
        g_keel_current_test_name[0] = '\0';
    }
}

static void keel_assert_eq_fail_fmt(const char* loc, const char* ctx, const char* detail) {
    fflush(NULL);
    const char* test_ctx = g_keel_current_test_name[0] ? g_keel_current_test_name
                                                       : ((ctx && ctx[0]) ? ctx : NULL);
    char buf[256];
    if (loc && loc[0] && test_ctx) {
        snprintf(buf, sizeof(buf), "%s (%s): assertion failed: %s", loc, test_ctx, detail);
    } else if (loc && loc[0]) {
        snprintf(buf, sizeof(buf), "%s: assertion failed: %s", loc, detail);
    } else if (test_ctx) {
        snprintf(buf, sizeof(buf), "(%s): assertion failed: %s", test_ctx, detail);
    } else {
        snprintf(buf, sizeof(buf), "assertion failed: %s", detail);
    }
    keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, buf);
}

void keel_assert_eq_i64(const char* loc, const char* ctx, int64_t a, int64_t b) {
    if (a != b) {
        char detail[96];
        snprintf(detail, sizeof(detail), "%lld != %lld", (long long)a, (long long)b);
        keel_assert_eq_fail_fmt(loc, ctx, detail);
    }
}

void keel_assert_eq_u64(const char* loc, const char* ctx, uint64_t a, uint64_t b) {
    if (a != b) {
        char detail[96];
        snprintf(detail, sizeof(detail), "%llu != %llu", (unsigned long long)a, (unsigned long long)b);
        keel_assert_eq_fail_fmt(loc, ctx, detail);
    }
}

void keel_assert_eq_f64(const char* loc, const char* ctx, double a, double b) {
    if (!(a == b)) {
        char detail[96];
        snprintf(detail, sizeof(detail), "%g != %g", a, b);
        keel_assert_eq_fail_fmt(loc, ctx, detail);
    }
}

void keel_assert_eq_bool(const char* loc, const char* ctx, bool a, bool b) {
    if (a != b) {
        char detail[32];
        snprintf(detail, sizeof(detail), "%s != %s", a ? "true" : "false", b ? "true" : "false");
        keel_assert_eq_fail_fmt(loc, ctx, detail);
    }
}

void keel_assert_eq_str(const char* loc, const char* ctx, bool eq, const char* a, const char* b) {
    if (!eq) {
        char detail[192];
        snprintf(detail, sizeof(detail), "\"%.64s\" != \"%.64s\"", a ? a : "", b ? b : "");
        keel_assert_eq_fail_fmt(loc, ctx, detail);
    }
}

void keel_assert_eq_check(const char* loc, const char* ctx, bool eq) {
    if (!eq) {
        keel_assert_eq_fail_fmt(loc, ctx, "left != right");
    }
}

void keel_assert_eq(int64_t a, int64_t b) {
    keel_assert_eq_i64(NULL, NULL, a, b);
}

/* ============================================================
 * MemManager 64KB Chunk/Slab Bridge (`new T` & `with (mem: ...)`)
 * ============================================================ */
static _Atomic(keel_chunk_mgr_t*) g_virtual_root_arena;

/* Custom MemManager handles are generation-tagged slot indices. Bit 0 marks a
 * custom handle so the arena hot path only pays one branch and real chunk
 * pointers stay untagged. Descriptors live in a reusable table: destroying one
 * returns its slot to the free list, so repeated `with (mem: custom)` scopes
 * use O(1) control-plane memory and a stale handle cannot alias a newer scope. */
#define KEEL_CUSTOM_MEM_SLOTS 1024
#define KEEL_CUSTOM_MEM_INDEX_BITS 10
#define KEEL_CUSTOM_MEM_INDEX_MASK ((uintptr_t)(KEEL_CUSTOM_MEM_SLOTS - 1))
#define KEEL_CUSTOM_MEM_GEN_SHIFT (KEEL_CUSTOM_MEM_INDEX_BITS + 1)

typedef struct {
    uint64_t generation;
    _Atomic(uint64_t) published_generation;
    void* state;
    keel_custom_alloc_fn alloc_fn;
    keel_custom_destroy_fn destroy_fn;
    keel_custom_used_fn used_fn;
    bool live;
} keel_custom_mem_mgr_t;

static keel_custom_mem_mgr_t g_custom_mem_slots[KEEL_CUSTOM_MEM_SLOTS];
static uint16_t g_custom_mem_free[KEEL_CUSTOM_MEM_SLOTS];
static size_t g_custom_mem_free_top;
static size_t g_custom_mem_high_water;
static size_t g_custom_mem_live;
static atomic_flag g_custom_mem_gate = ATOMIC_FLAG_INIT;

static void lock_custom_mem(void) {
    while (atomic_flag_test_and_set_explicit(&g_custom_mem_gate, memory_order_acquire)) {}
}

static void unlock_custom_mem(void) { atomic_flag_clear_explicit(&g_custom_mem_gate, memory_order_release); }

static bool custom_mem_parts(const void* handle, size_t* index_out, uint64_t* generation_out) {
    const uintptr_t bits = (uintptr_t)handle;
    if ((bits & KOVA_CUSTOM_MEM_TAG) == 0) return false;
    const size_t index = (size_t)((bits >> 1) & KEEL_CUSTOM_MEM_INDEX_MASK);
    const uint64_t generation = (uint64_t)bits >> KEEL_CUSTOM_MEM_GEN_SHIFT;
    if (index >= KEEL_CUSTOM_MEM_SLOTS) return false;
    *index_out = index;
    *generation_out = generation;
    return true;
}

static keel_custom_mem_mgr_t* custom_mem_mgr(const void* handle) {
    size_t index;
    uint64_t generation;
    if (!custom_mem_parts(handle, &index, &generation)) return NULL;
    keel_custom_mem_mgr_t* slot = &g_custom_mem_slots[index];
    /* As before, the owner must outlive every callback. Publish initialized
     * descriptors once so allocation needs no global table lock. */
    if (generation == 0 ||
        atomic_load_explicit(&slot->published_generation, memory_order_acquire) != generation)
        return NULL;
    return slot;
}

int64_t keel_custom_mem_mgr_create(void* state, keel_custom_alloc_fn alloc_fn,
                                   keel_custom_destroy_fn destroy_fn,
                                   keel_custom_used_fn used_fn) {
    if (!alloc_fn) return 0;
    lock_custom_mem();
    size_t index;
    if (g_custom_mem_free_top) {
        index = g_custom_mem_free[--g_custom_mem_free_top];
    } else if (g_custom_mem_high_water < KEEL_CUSTOM_MEM_SLOTS) {
        index = g_custom_mem_high_water++;
    } else {
        unlock_custom_mem();
        return 0;
    }
    keel_custom_mem_mgr_t* slot = &g_custom_mem_slots[index];
    if (++slot->generation == 0) slot->generation = 1;
    slot->state = state;
    slot->alloc_fn = alloc_fn;
    slot->destroy_fn = destroy_fn;
    slot->used_fn = used_fn;
    slot->live = true;
    atomic_store_explicit(&slot->published_generation, slot->generation, memory_order_release);
    ++g_custom_mem_live;
    const uint64_t handle = (slot->generation << KEEL_CUSTOM_MEM_GEN_SHIFT) |
                            ((uint64_t)index << 1) | KOVA_CUSTOM_MEM_TAG;
    unlock_custom_mem();
    return (int64_t)handle;
}

void keel_custom_mem_mgr_destroy(int64_t handle) {
    size_t index;
    uint64_t generation;
    if (!custom_mem_parts((void*)(uintptr_t)handle, &index, &generation)) return;
    keel_custom_mem_mgr_t* mgr = &g_custom_mem_slots[index];
    keel_custom_destroy_fn destroy_fn = NULL;
    void* state = NULL;
    lock_custom_mem();
    if (mgr->live && mgr->generation == generation) {
        destroy_fn = mgr->destroy_fn;
        state = mgr->state;
        atomic_store_explicit(&mgr->published_generation, 0, memory_order_release);
        mgr->live = false;
        mgr->state = NULL;
        mgr->alloc_fn = NULL;
        mgr->destroy_fn = NULL;
        mgr->used_fn = NULL;
        g_custom_mem_free[g_custom_mem_free_top++] = (uint16_t)index;
        --g_custom_mem_live;
    }
    unlock_custom_mem();
    if (destroy_fn) destroy_fn(state);
}

int64_t keel_scope_arena_mem_handle_create(void* state, keel_custom_alloc_fn alloc_fn,
                                           keel_custom_destroy_fn destroy_fn,
                                           keel_custom_used_fn used_fn) {
    return keel_custom_mem_mgr_create(state, alloc_fn, destroy_fn, used_fn);
}

void keel_scope_arena_mem_handle_destroy(int64_t handle) {
    keel_custom_mem_mgr_destroy(handle);
}

int64_t keel_custom_mem_mgr_used(int64_t handle) {
    size_t index;
    uint64_t generation;
    if (!custom_mem_parts((void*)(uintptr_t)handle, &index, &generation)) return -1;
    keel_custom_mem_mgr_t* mgr = &g_custom_mem_slots[index];
    lock_custom_mem();
    keel_custom_used_fn used_fn = NULL;
    void* state = NULL;
    bool valid = false;
    if (mgr->live && mgr->generation == generation) {
        valid = true;
        used_fn = mgr->used_fn;
        state = mgr->state;
    }
    unlock_custom_mem();
    if (!valid) return -1;
    return used_fn ? used_fn(state) : 0;
}

size_t keel_custom_mem_mgr_live_count(void) {
    lock_custom_mem();
    const size_t live = g_custom_mem_live;
    unlock_custom_mem();
    return live;
}

static void* custom_mem_alloc_aligned(keel_custom_mem_mgr_t* mgr, int64_t size, int64_t align) {
    if (size <= 0) size = 8;
    if (align <= 0) align = 16;
    void* ptr = mgr->alloc_fn(mgr->state, size, align);
    if (ptr && ((uintptr_t)ptr % (uintptr_t)align) != 0) {
        keel_trap("custom MemManager returned misaligned storage");
    }
    return ptr;
}

static bool custom_mem_size_representable(size_t value) {
#if SIZE_MAX > UINT64_C(0x7fffffffffffffff)
    return value <= (size_t)INT64_MAX;
#else
    (void)value;
    return true;
#endif
}

static void* custom_mem_alloc(keel_custom_mem_mgr_t* mgr, int64_t size) {
    return custom_mem_alloc_aligned(mgr, size, 16);
}

static void evidence_push(keel_evidence_frame_t** slot, keel_evidence_frame_t* frame,
                           keel_cleanup_node_t* cleanup, void* payload, keel_cleanup_fn_t restore) {
    *frame = (keel_evidence_frame_t){*slot, payload};
    keel_cleanup_push(cleanup, KEEL_CLEANUP_KIND_EVIDENCE, restore, frame);
    *slot = frame;
}

static void evidence_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (cleanup->ctx != frame) keel_rt_fatal_trap("evidence frame and cleanup do not match");
    keel_cleanup_remove(cleanup);
    cleanup->fn(frame, KEEL_CLEANUP_NORMAL);
}

static void evidence_restore(keel_evidence_frame_t** slot, keel_evidence_frame_t* frame) {
    if (*slot != frame) keel_rt_fatal_trap("evidence pop out of order");
    *slot = frame->prev;
}

static void restore_mem(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_evidence_frame_t* frame = ctx;
    evidence_restore(&current_scopes()->mem_top, frame);
    keel_current_frame()->mem_mgr = frame->payload;
}

static void restore_ctx(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    evidence_restore(&current_scopes()->ctx_top, ctx);
}

static void restore_err(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    evidence_restore(&current_scopes()->err_top, ctx);
}

static void restore_task(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    evidence_restore(&current_scopes()->task_top, ctx);
}

static void push_mem(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr,
                     keel_cleanup_fn_t restore) {
    keel_context_frame_t* context = keel_current_frame();
    evidence_push(&current_scopes()->mem_top, frame, cleanup, context->mem_mgr, restore);
    context->mem_mgr = mgr;
}

void keel_evidence_mem_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr) {
    push_mem(frame, cleanup, mgr, restore_mem);
}

void keel_evidence_mem_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) { evidence_pop(frame, cleanup); }

void keel_evidence_ctx_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            keel_ctx_evidence_t* entry) {
    evidence_push(&current_scopes()->ctx_top, frame, cleanup, entry, restore_ctx);
}

void keel_evidence_ctx_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) { evidence_pop(frame, cleanup); }

void keel_evidence_ctx_pop_if_armed(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    if (!cleanup || !cleanup->armed) return;
    evidence_pop(frame, cleanup);
}

void keel_evidence_err_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup,
                            keel_error_manager_t* mgr) {
    evidence_push(&current_scopes()->err_top, frame, cleanup, mgr, restore_err);
}

void keel_evidence_err_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) { evidence_pop(frame, cleanup); }

void keel_evidence_task_push(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup, void* mgr) {
    evidence_push(&current_scopes()->task_top, frame, cleanup, mgr, restore_task);
}

void keel_evidence_task_pop(keel_evidence_frame_t* frame, keel_cleanup_node_t* cleanup) {
    evidence_pop(frame, cleanup);
}

void* keel_evidence_task_current(void) {
    keel_evidence_frame_t* frame = current_scopes()->task_top;
    return frame ? frame->payload : NULL;
}

static void restore_legacy_mem(void* ctx, keel_cleanup_reason_t reason) {
    restore_mem(ctx, reason);
    --current_scopes()->mem_depth;
}

static void restore_legacy_err(void* ctx, keel_cleanup_reason_t reason) {
    restore_err(ctx, reason);
    --current_scopes()->err_depth;
}

static keel_trap_decision_t legacy_err_decide(void* ctx, const keel_trap_info_t* info, bool locked) {
    keel_legacy_err_evidence_t* entry = ctx;
    return entry->handler(entry->ctx, trap_kind_name(info->kind), info->message, locked) ==
                   KEEL_TRAP_ISOLATE_TASK
        ? KEEL_TRAP_DECISION_ISOLATE_TASK : KEEL_TRAP_DECISION_POISON_AND_ABORT;
}

void keel_err_mgr_push(keel_trap_handler_fn on_trap, void* ctx) {
    keel_scope_stacks_t* scopes = current_scopes();
    if (scopes->err_depth == KEEL_ERR_MGR_MAX) keel_trap("ErrorManager stack overflow");
    keel_legacy_err_evidence_t* entry = &scopes->legacy_err[scopes->err_depth++];
    entry->handler = on_trap;
    entry->ctx = ctx;
    entry->manager = (keel_error_manager_t){on_trap ? legacy_err_decide : NULL, entry};
    evidence_push(&scopes->err_top, &entry->binding.frame, &entry->binding.cleanup,
                  &entry->manager, restore_legacy_err);
}

void keel_err_mgr_pop(void) {
    keel_scope_stacks_t* scopes = current_scopes();
    if (!scopes->err_depth) return;
    keel_evidence_binding_t* binding = &scopes->legacy_err[scopes->err_depth - 1].binding;
    if (scopes->err_top == &binding->frame) evidence_pop(&binding->frame, &binding->cleanup);
}

#if defined(_WIN32)
static INIT_ONCE arena_key_once = INIT_ONCE_STATIC_INIT;
static DWORD arena_key;
static void CALLBACK dispose_thread_arena(void* arg) { keel_chunk_mgr_dispose(arg); }
static BOOL CALLBACK create_arena_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once; (void)arg; (void)context;
    arena_key = FlsAlloc(dispose_thread_arena);
    return arena_key != FLS_OUT_OF_INDEXES;
}
static bool init_arena_key(void) { return InitOnceExecuteOnce(&arena_key_once, create_arena_key, NULL, NULL) != 0; }
static keel_chunk_mgr_t* get_thread_arena(void) { return FlsGetValue(arena_key); }
static bool set_thread_arena(keel_chunk_mgr_t* arena) { return FlsSetValue(arena_key, arena) != 0; }
#else
static pthread_once_t arena_key_once = PTHREAD_ONCE_INIT;
static pthread_key_t arena_key;
static bool arena_key_ready;
static void dispose_thread_arena(void* arg) { keel_chunk_mgr_dispose(arg); }
static void create_arena_key(void) { arena_key_ready = pthread_key_create(&arena_key, dispose_thread_arena) == 0; }
static bool init_arena_key(void) { return pthread_once(&arena_key_once, create_arena_key) == 0 && arena_key_ready; }
static keel_chunk_mgr_t* get_thread_arena(void) { return pthread_getspecific(arena_key); }
static bool set_thread_arena(keel_chunk_mgr_t* arena) { return pthread_setspecific(arena_key, arena) == 0; }
#endif

static keel_chunk_mgr_t* thread_root_arena(void) {
    if (!init_arena_key()) return NULL;
    keel_chunk_mgr_t* arena = get_thread_arena();
    if (arena) return arena;
    arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    if (arena && !set_thread_arena(arena)) {
        keel_chunk_mgr_dispose(arena);
        return NULL;
    }
    return arena;
}

static keel_chunk_mgr_t* virtual_root_arena(void) {
    if (!atomic_load_explicit(&g_default_domain_booted, memory_order_acquire)) keel_rt_domain_boot();
    keel_chunk_mgr_t* existing = atomic_load_explicit(&g_virtual_root_arena, memory_order_acquire);
    if (existing) return existing;
    keel_chunk_mgr_t* arena = keel_chunk_mgr_create(KEEL_CHUNK_SIZE);
    if (!arena) return NULL;
    if (atomic_compare_exchange_strong_explicit(&g_virtual_root_arena, &existing, arena,
                                                 memory_order_acq_rel, memory_order_acquire)) return arena;
    keel_chunk_mgr_dispose(arena);
    return existing;
}

/* ScopeArena's malloc blocks are independent of the aligned runtime arena
 * pool. Idle storage holds its own links, retained ledger root and finalizer.
 * No callback runs under the cache registry lock or a shard mutex. */
enum { POOL_SHARDS = 16, POOL_CLASSES = 3, POOL_SLOTS = 3, POOL_LIMIT = 64 << 20 };
static const int64_t pool_sizes[] = {65536 + 16, 262144 + 16, 1048576 + 16};
static const int64_t pool_global_limits[] = {16 << 20, 24 << 20, 24 << 20};

typedef struct scope_idle {
    struct scope_idle* next;
    int64_t root;
    keel_pool_dispose_fn dispose;
    int64_t bytes;
} scope_idle_t;
_Static_assert(offsetof(scope_idle_t, root) == 8, "idle ledger occupies header word 1");

typedef struct scope_cache {
    struct scope_cache* next;
    /* Two 64 KiB slots and one 256 KiB slot. A concurrent drain can take
     * a slot, but only the owner publishes into it. No shared stack/ABA. */
    _Atomic(scope_idle_t*) slots[POOL_SLOTS];
    // Single writer, sampled concurrently under the registry lifetime lock.
    _Atomic uint64_t hits, misses;
} scope_cache_t;

static struct {
    keel_lightlock_t lock;
    scope_idle_t* head[POOL_CLASSES];
} pool_shards[POOL_SHARDS];
static keel_lightlock_t pool_registry_lock;
static scope_cache_t* pool_caches;
static _Atomic int64_t g_pool_idle_bytes, pool_global[POOL_CLASSES];
static _Atomic int64_t pool_frees;
// Also count calls that cannot attach a cache (e.g. late TLS destructors).
static _Atomic uint64_t pool_retired_hits, pool_retired_misses;

static void pool_record(scope_cache_t* cache, bool hit) {
    if (!cache) {
        atomic_fetch_add_explicit(hit ? &pool_retired_hits : &pool_retired_misses,
                                  1, memory_order_relaxed);
        return;
    }
    _Atomic uint64_t* count = hit ? &cache->hits : &cache->misses;
    uint64_t n = atomic_load_explicit(count, memory_order_relaxed);
    atomic_store_explicit(count, n + 1, memory_order_relaxed);
}

static unsigned pool_preferred(void) {
#if defined(_WIN32)
    uintptr_t id = GetCurrentThreadId();
#else
    uintptr_t id = (uintptr_t)pthread_self();
#endif
    return (id ^ (id >> 8) ^ (id >> 16)) % POOL_SHARDS;
}

static bool pool_reserve(_Atomic int64_t* total, int64_t bytes, int64_t cap) {
    int64_t old = atomic_load(total);
    while (old <= cap - bytes) {
        if (atomic_compare_exchange_weak(total, &old, old + bytes)) return true;
    }
    return false;
}

static bool pool_publish_global(scope_idle_t* block, unsigned cls) {
    if (!pool_reserve(&pool_global[cls], block->bytes, pool_global_limits[cls])) return false;
    unsigned i = pool_preferred();
    keel_lightlock_lock(&pool_shards[i].lock);
    block->next = pool_shards[i].head[cls];
    pool_shards[i].head[cls] = block;
    keel_lightlock_unlock(&pool_shards[i].lock);
    return true;
}

static void pool_dispose_list(scope_idle_t* list) {
    while (list) {
        scope_idle_t* next = list->next;
        atomic_fetch_add(&pool_frees, 1);
#if !defined(__wasm__) && !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
        if (keel_mem_asan_active() && (size_t)list->bytes > sizeof(scope_idle_t)) {
            keel_mem_asan_unpoison((char*)list + sizeof(scope_idle_t),
                                   (size_t)list->bytes - sizeof(scope_idle_t));
        }
#endif
        list->dispose(list->root, (int64_t)(uintptr_t)list, list->bytes);
        list = next;
    }
}

static scope_idle_t* pool_take_slot(scope_cache_t* cache, unsigned slot) {
    return atomic_exchange(&cache->slots[slot], NULL);
}

static void pool_detach(scope_cache_t* cache, bool migrate, scope_idle_t** retired) {
    for (unsigned slot = 0; slot < POOL_SLOTS; ++slot) {
        scope_idle_t* block = pool_take_slot(cache, slot);
        if (!block || (migrate && pool_publish_global(block, slot == 2))) continue;
        atomic_fetch_sub(&g_pool_idle_bytes, block->bytes);
        block->next = *retired;
        *retired = block;
    }
}

static void pool_exit_cache(scope_cache_t* cache) {
    scope_idle_t* retired = NULL;
    keel_lightlock_lock(&pool_registry_lock);
    scope_cache_t** link = &pool_caches;
    while (*link != cache) link = &(*link)->next;
    *link = cache->next;
    atomic_fetch_add_explicit(&pool_retired_hits, atomic_load_explicit(&cache->hits, memory_order_relaxed),
                              memory_order_relaxed);
    atomic_fetch_add_explicit(&pool_retired_misses, atomic_load_explicit(&cache->misses, memory_order_relaxed),
                              memory_order_relaxed);
    pool_detach(cache, true, &retired);
    keel_lightlock_unlock(&pool_registry_lock);
    free(cache);
    pool_dispose_list(retired);
}

static bool pool_locks_ok;

static bool pool_init_locks(void) {
    if (!keel_lightlock_init(&pool_registry_lock)) return false;
    for (unsigned i = 0; i < POOL_SHARDS; ++i) {
        if (!keel_lightlock_init(&pool_shards[i].lock)) {
            while (i > 0) keel_lightlock_destroy(&pool_shards[--i].lock);
            keel_lightlock_destroy(&pool_registry_lock);
            return false;
        }
    }
    return true;
}

#if !defined(__APPLE__)
static KEEL_THREAD_LOCAL bool pool_exited;
#endif
static _Atomic bool pool_process_exiting;
static void pool_drain_at_exit(void);

#if defined(_WIN32)
static INIT_ONCE pool_once = INIT_ONCE_STATIC_INIT;
static DWORD pool_key = FLS_OUT_OF_INDEXES;
static bool pool_has_exited(void) { return pool_exited; }
static void pool_mark_exited(void) {
    pool_exited = true;
    if (pool_key != FLS_OUT_OF_INDEXES) FlsSetValue(pool_key, NULL);
}
static void CALLBACK pool_exit(void* arg) {
    if (FlsGetValue(pool_key) == arg) {
        pool_exited = true;
        FlsSetValue(pool_key, NULL);
    }
    pool_exit_cache(arg);
}
static void NTAPI keel_pool_thread_detach(PVOID module, DWORD reason, PVOID reserved) {
    (void)module; (void)reserved;
    if (reason == DLL_THREAD_DETACH || reason == DLL_PROCESS_DETACH) pool_exited = true;
}
#ifdef _MSC_VER
#pragma section(".CRT$XLA1", long, read)
#ifdef _WIN64
#pragma comment(linker, "/include:_tls_used")
#pragma comment(linker, "/include:keel_pool_thread_detach_cb")
#else
#pragma comment(linker, "/include:__tls_used")
#pragma comment(linker, "/include:_keel_pool_thread_detach_cb")
#endif
__declspec(allocate(".CRT$XLA1")) PIMAGE_TLS_CALLBACK const keel_pool_thread_detach_cb = keel_pool_thread_detach;
#else
PIMAGE_TLS_CALLBACK const keel_pool_thread_detach_cb __attribute__((section(".CRT$XLA1"), used)) = keel_pool_thread_detach;
#endif
static BOOL CALLBACK pool_init(PINIT_ONCE once, PVOID arg, PVOID* ctx) {
    (void)once; (void)arg; (void)ctx;
    pool_locks_ok = pool_init_locks();
    if (!pool_locks_ok) return TRUE;
    pool_key = FlsAlloc(pool_exit);
    (void)atexit(pool_drain_at_exit);
    return TRUE;
}
static bool pool_ready(void) {
    return InitOnceExecuteOnce(&pool_once, pool_init, NULL, NULL) && pool_locks_ok;
}
static scope_cache_t* pool_current(void) { return pool_key == FLS_OUT_OF_INDEXES ? NULL : FlsGetValue(pool_key); }
static bool pool_attach(scope_cache_t* c) { return pool_key != FLS_OUT_OF_INDEXES && FlsSetValue(pool_key, c); }
#else
#if !defined(PTHREAD_DESTRUCTOR_ITERATIONS)
#define PTHREAD_DESTRUCTOR_ITERATIONS 4
#endif
static pthread_once_t pool_once = PTHREAD_ONCE_INIT;
static pthread_key_t pool_key;
static bool pool_has_key;
static unsigned char pool_tombstones[PTHREAD_DESTRUCTOR_ITERATIONS + 1];
static bool pool_is_tombstone(const void* ptr) {
    uintptr_t addr = (uintptr_t)ptr;
    uintptr_t base = (uintptr_t)pool_tombstones;
    return addr >= base && addr < base + sizeof(pool_tombstones);
}
static bool pool_has_exited(void) {
    if (pool_has_key && pool_is_tombstone(pthread_getspecific(pool_key))) return true;
#if !defined(__APPLE__)
    if (pool_exited) return true;
#endif
    return false;
}
static void pool_mark_exited(void) {
    if (pool_has_key) (void)pthread_setspecific(pool_key, &pool_tombstones[0]);
#if !defined(__APPLE__)
    pool_exited = true;
#endif
}
static void pool_exit(void* arg) {
    if (pool_is_tombstone(arg)) {
        size_t idx = (size_t)((const unsigned char*)arg - pool_tombstones);
        if (idx + 1 < sizeof(pool_tombstones)) {
            (void)pthread_setspecific(pool_key, &pool_tombstones[idx + 1]);
        }
        return;
    }
    pool_mark_exited();
    pool_exit_cache(arg);
}
static void pool_init(void) {
    pool_locks_ok = pool_init_locks();
    if (!pool_locks_ok) return;
    pool_has_key = pthread_key_create(&pool_key, pool_exit) == 0;
    (void)atexit(pool_drain_at_exit);
}
static bool pool_ready(void) {
    pthread_once(&pool_once, pool_init);
    return pool_locks_ok;
}
static scope_cache_t* pool_current(void) {
    if (!pool_has_key) return NULL;
    void* raw = pthread_getspecific(pool_key);
    return pool_is_tombstone(raw) ? NULL : (scope_cache_t*)raw;
}
static bool pool_attach(scope_cache_t* c) { return pool_has_key && pthread_setspecific(pool_key, c) == 0; }
#endif

static void pool_drain_at_exit(void) {
    atomic_store_explicit(&pool_process_exiting, true, memory_order_release);
    scope_cache_t* cache = pool_current();
    pool_mark_exited();
    if (cache) pool_exit_cache(cache);
    keel_chunk_pool_drain_all();
}

static scope_cache_t* pool_local(void) {
    if (pool_has_exited()) return NULL;
    scope_cache_t* cache = pool_current();
    if (cache) return cache;
    cache = calloc(1, sizeof(*cache));
    if (!cache || !pool_attach(cache)) {
        free(cache);
        return NULL;
    }
    keel_lightlock_lock(&pool_registry_lock);
    cache->next = pool_caches;
    pool_caches = cache;
    keel_lightlock_unlock(&pool_registry_lock);
    return cache;
}

int64_t keel_scope_pool_acquire(int64_t cls) {
    if ((uint64_t)cls >= POOL_CLASSES) return 0;
    if (!pool_ready()) {
        pool_record(NULL, false);
        return 0;
    }
    scope_idle_t* block = NULL;
    scope_cache_t* cache = atomic_load_explicit(&pool_process_exiting, memory_order_acquire)
        ? NULL : pool_local();
    if (cache && cls < 2) {
        block = pool_take_slot(cache, cls == 0 ? 0 : 2);
        if (!block && cls == 0) block = pool_take_slot(cache, 1);
    }
    if (!block && atomic_load(&pool_global[cls])) {
        unsigned start = pool_preferred();
        for (unsigned n = 0; !block && n < POOL_SHARDS; ++n) {
            unsigned i = (start + n) % POOL_SHARDS;
            keel_lightlock_lock(&pool_shards[i].lock);
            block = pool_shards[i].head[cls];
            if (block) pool_shards[i].head[cls] = block->next;
            keel_lightlock_unlock(&pool_shards[i].lock);
        }
        if (block) atomic_fetch_sub(&pool_global[cls], block->bytes);
    }
    pool_record(cache, block != NULL);
    if (!block) return 0;
    atomic_fetch_sub(&g_pool_idle_bytes, block->bytes);
#if !defined(__wasm__) && !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    if (keel_mem_asan_active() && (size_t)block->bytes > sizeof(scope_idle_t)) {
        keel_mem_asan_unpoison((char*)block + sizeof(scope_idle_t),
                               (size_t)block->bytes - sizeof(scope_idle_t));
    }
#endif
    return (int64_t)(uintptr_t)block;
}

/* Prefer evicting shared blocks. Serialize eviction with cache destruction
 * so a TLS block cannot migrate to a shard we have already scanned. */
static void pool_trim_to(int64_t target) {
    if (atomic_load(&g_pool_idle_bytes) <= target || !pool_ready()) return;
    scope_idle_t* retired = NULL;
    keel_lightlock_lock(&pool_registry_lock);
    for (unsigned i = 0; i < POOL_SHARDS && atomic_load(&g_pool_idle_bytes) > target; ++i) {
        keel_lightlock_lock(&pool_shards[i].lock);
        for (unsigned cls = 0; cls < POOL_CLASSES; ++cls) {
            scope_idle_t** head = &pool_shards[i].head[cls];
            while (*head && atomic_load(&g_pool_idle_bytes) > target) {
                scope_idle_t* block = *head;
                *head = block->next;
                atomic_fetch_sub(&pool_global[cls], block->bytes);
                atomic_fetch_sub(&g_pool_idle_bytes, block->bytes);
                block->next = retired;
                retired = block;
            }
        }
        keel_lightlock_unlock(&pool_shards[i].lock);
    }
    for (scope_cache_t* cache = pool_caches; cache && atomic_load(&g_pool_idle_bytes) > target; cache = cache->next)
        pool_detach(cache, false, &retired);
    keel_lightlock_unlock(&pool_registry_lock);
    pool_dispose_list(retired);
}

void keel_scope_pool_release(int64_t cls, int64_t addr, int64_t root, keel_pool_dispose_fn dispose) {
    if ((uint64_t)cls >= POOL_CLASSES || !addr || !dispose) { fflush(NULL); abort(); }
    int64_t bytes = pool_sizes[cls];
    if (!pool_ready()) {
        atomic_fetch_add(&pool_frees, 1);
        dispose(root, addr, bytes);
        return;
    }
    scope_idle_t* block = (scope_idle_t*)(uintptr_t)addr;
    *block = (scope_idle_t){NULL, root, dispose, bytes};
#if !defined(__wasm__) && !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    if (keel_mem_asan_active() && (size_t)bytes > sizeof(scope_idle_t)) {
        keel_mem_asan_poison((char*)block + sizeof(scope_idle_t),
                             (size_t)bytes - sizeof(scope_idle_t));
    }
#endif
    if (!atomic_load_explicit(&pool_process_exiting, memory_order_acquire)) {
        if (pool_reserve(&g_pool_idle_bytes, bytes, POOL_LIMIT)) {
            scope_cache_t* cache = cls < 2 ? pool_local() : NULL;
            if (cache) {
                for (unsigned slot = cls == 0 ? 0 : 2; slot < (cls == 0 ? 2 : 3); ++slot) {
                    if (atomic_load(&cache->slots[slot])) continue;
                    atomic_store(&cache->slots[slot], block);
                    return;
                }
            }
            if (pool_publish_global(block, (unsigned)cls)) return;
            atomic_fetch_sub(&g_pool_idle_bytes, bytes);
        } else {
            // Admission at the process ceiling starts a 75% low-water eviction.
            pool_trim_to(POOL_LIMIT * 3 / 4);
        }
    }
    pool_dispose_list(block);
}

void keel_chunk_pool_drain_all(void) { pool_trim_to(0); }

static int64_t pool_cache_stat(int64_t field) {
    bool ready = pool_ready();
    if (ready) keel_lightlock_lock(&pool_registry_lock);
    uint64_t n = 0;
    if (field == 1) n = atomic_load_explicit(&pool_retired_hits, memory_order_relaxed);
    if (field == 2) n = atomic_load_explicit(&pool_retired_misses, memory_order_relaxed);
    // Unlink and folding share this lock, so a cache contributes exactly
    // once. Count occupied slots by class without borrowing a block that
    // a concurrent acquire or drain can immediately free.
    for (scope_cache_t* c = pool_caches; c; c = c->next) {
        if (field == 4) {
            for (unsigned i = 0; i < POOL_SLOTS; ++i)
                if (atomic_load_explicit(&c->slots[i], memory_order_relaxed))
                    n += pool_sizes[i == 2];
        } else {
            n += atomic_load_explicit(field == 1 ? &c->hits : &c->misses, memory_order_relaxed);
        }
    }
    if (ready) keel_lightlock_unlock(&pool_registry_lock);
    return (int64_t)n;
}

int64_t keel_scope_pool_stat(int64_t field) {
    switch (field) {
        case 0: return atomic_load(&g_pool_idle_bytes);
        case 1:
        case 2:
        case 4: return pool_cache_stat(field);
        case 3: return atomic_load(&pool_frees);
        case 5: return atomic_load(&pool_global[0]) + atomic_load(&pool_global[1]) + atomic_load(&pool_global[2]);
        default: return 0;
    }
}

static void destroy_runtime_roots(keel_domain_t* domain, keel_shutdown_phase_t phase, void* ctx) {
    (void)domain; (void)phase; (void)ctx;
    if (pool_ready()) {
        keel_chunk_pool_drain_all();
        scope_cache_t* cache = pool_current();
        if (cache && pool_attach(NULL)) pool_exit_cache(cache);
    }
    keel_chunk_mgr_dispose(atomic_exchange_explicit(&g_virtual_root_arena, NULL, memory_order_acq_rel));
    if (init_arena_key()) {
        keel_chunk_mgr_t* arena = get_thread_arena();
        if (arena && set_thread_arena(NULL)) keel_chunk_mgr_dispose(arena);
    }
}

void* keel_arena_create(int64_t capacity) {
    if (capacity <= 0) capacity = (int64_t)KEEL_CHUNK_SIZE;
    keel_chunk_mgr_t* m = keel_chunk_mgr_create(capacity);
    if (!m) keel_trap("out of memory creating 64KB chunk MemManager");
    return m;
}

void keel_arena_destroy(void* mgr) {
    if (kova_mem_handle_is_custom(mgr)) {
        keel_custom_mem_mgr_destroy((int64_t)(uintptr_t)mgr);
        return;
    }
    keel_chunk_mgr_dispose(mgr);
}

int64_t keel_arena_used(void* mgr) {
    if (kova_mem_handle_is_custom(mgr)) return keel_custom_mem_mgr_used((int64_t)(uintptr_t)mgr);
    return keel_chunk_mgr_stats(mgr).used_bytes;
}

int64_t keel_arena_live(void* mgr) {
    if (kova_mem_handle_is_custom(mgr)) return 0;
    return keel_chunk_mgr_stats(mgr).live_objects;
}

void* keel_mem_current(void) {
    keel_chunk_mgr_t* mgr = keel_current_frame()->mem_mgr;
    if (mgr || current_scopes()->mem_top) return mgr;
    return keel_carrier_is_coroutine() ? virtual_root_arena() : thread_root_arena();
}

#if INTPTR_MAX == INT64_MAX
_Static_assert(offsetof(keel_context_frame_t, mem_ledger) == 40,
               "64-bit keel_context_frame_t.mem_ledger offset must match FRAME_LEDGER");
#endif

static _Atomic uintptr_t g_mem_ledger_retain_fn;
static _Atomic uintptr_t g_mem_ledger_release_fn;

uintptr_t keel_mem_ledger_current(void) {
    const keel_context_frame_t* frame = keel_current_frame();
    return frame ? frame->mem_ledger : 0;
}

uintptr_t keel_mem_ledger_swap(uintptr_t next) {
    keel_context_frame_t* frame = keel_current_frame();
    if (!frame) return 0;
    uintptr_t prev = frame->mem_ledger;
    frame->mem_ledger = next;
    return prev;
}

void keel_mem_ledger_register_lifecycle(keel_mem_ledger_ref_fn_t retain_fn,
                                        keel_mem_ledger_ref_fn_t release_fn) {
    atomic_store_explicit(&g_mem_ledger_retain_fn, (uintptr_t)retain_fn, memory_order_release);
    atomic_store_explicit(&g_mem_ledger_release_fn, (uintptr_t)release_fn, memory_order_release);
}

uintptr_t keel_mem_ledger_retain_current(void) {
    uintptr_t cur = keel_mem_ledger_current();
    if (!cur) return 0;
    keel_mem_ledger_ref_fn_t fn =
        (keel_mem_ledger_ref_fn_t)atomic_load_explicit(&g_mem_ledger_retain_fn, memory_order_acquire);
    if (fn) fn(cur);
    return cur;
}

void keel_mem_ledger_release(uintptr_t ledger) {
    if (!ledger) return;
    keel_mem_ledger_ref_fn_t fn =
        (keel_mem_ledger_ref_fn_t)atomic_load_explicit(&g_mem_ledger_release_fn, memory_order_acquire);
    if (fn) fn(ledger);
}

void keel_mem_push(void* mgr) {
    keel_scope_stacks_t* scopes = current_scopes();
    if (scopes->mem_depth == KEEL_SCOPE_MEM_MAX) keel_trap("context.mem stack overflow");
    keel_evidence_binding_t* binding = &scopes->legacy_mem[scopes->mem_depth++];
    push_mem(&binding->frame, &binding->cleanup, mgr, restore_legacy_mem);
}

void keel_mem_pop(void) {
    keel_scope_stacks_t* scopes = current_scopes();
    if (!scopes->mem_depth) return;
    keel_evidence_binding_t* binding = &scopes->legacy_mem[scopes->mem_depth - 1];
    if (scopes->mem_top == &binding->frame) evidence_pop(&binding->frame, &binding->cleanup);
}

static void trap_mem_budget(int64_t requested, int64_t used, const keel_chunk_mgr_t* chunk) {
    char message[320], budget[32] = "unknown";
    if (chunk) snprintf(budget, sizeof(budget), "%lld", (long long)chunk->budget_bytes);
    snprintf(message, sizeof(message),
             "%s manager=%s requested_bytes=%lld used_bytes=%lld budget_bytes=%s task=%p%s%s",
             budget_trap_prefix, chunk ? "chunk" : "custom", (long long)requested,
             (long long)used, budget, (void*)keel_carrier_bound(),
             g_keel_current_test_name[0] ? " test=" : "", g_keel_current_test_name);
    keel_trap(message);
}

void* keel_arena_alloc(void* mgr, int64_t size) {
    void* target = mgr ? mgr : keel_mem_current();
    if (size <= 0) size = 8;
    if (kova_mem_handle_is_custom(target)) {
        keel_custom_mem_mgr_t* custom = custom_mem_mgr(target);
        if (!custom) keel_trap("invalid custom MemManager handle");
        void* ptr = custom_mem_alloc(custom, size);
        if (!ptr) {
            int64_t used = custom->used_fn ? custom->used_fn(custom->state) : 0;
            trap_mem_budget(size, used, NULL);
        }
        return ptr;
    }
    keel_chunk_mgr_t* m = (keel_chunk_mgr_t*)target;
    keel_managed_ref_t ref = keel_chunk_mgr_alloc(m, (size_t)size);
    if (!ref.ptr) {
        const int64_t used = keel_chunk_mgr_stats(m).used_bytes;
        if (!used) keel_trap("allocation from destroyed MemManager");
        trap_mem_budget(size, used, m);
    }
    return ref.ptr;
}

void* keel_mem_scoped_alloc(void* arena, size_t size, size_t align) {
    if (!arena) return NULL;
    if ((align & (align - 1)) != 0) {
        keel_trap("invalid scoped allocation alignment");
    }
    if (kova_mem_handle_is_custom(arena)) {
        keel_custom_mem_mgr_t* custom = custom_mem_mgr(arena);
        if (!custom) keel_trap("invalid custom MemManager handle");
        if (!custom_mem_size_representable(size) || !custom_mem_size_representable(align)) {
            return NULL;
        }
        return custom_mem_alloc_aligned(custom, size == 0 ? 8 : (int64_t)size,
                                        align == 0 ? 16 : (int64_t)align);
    }
    return keel_chunk_mgr_alloc_aligned((keel_chunk_mgr_t*)arena, size, align);
}

keel_chunk_mgr_t* keel_mem_scoped_arena(void) {
    if (!current_scopes()->mem_top && !keel_carrier_is_coroutine()) return NULL;
    return keel_current_frame()->mem_mgr;
}

bool keel_mem_has_scoped_arena(void) { return keel_mem_scoped_arena() != NULL; }

char* keel_rt_alloc_cstr(size_t len) {
    if (len == SIZE_MAX) return NULL;
    void* arena = keel_mem_scoped_arena();
    if (!arena) return malloc(len + 1);
    if (kova_mem_handle_is_custom(arena)) {
        keel_custom_mem_mgr_t* custom = custom_mem_mgr(arena);
        if (!custom) keel_trap("invalid custom MemManager handle");
        if (!custom_mem_size_representable(len + 1)) return NULL;
        return custom_mem_alloc(custom, (int64_t)(len + 1));
    }
    return keel_chunk_mgr_alloc_bytes((keel_chunk_mgr_t*)arena, len + 1);
}

static const void* evidence_address(uint64_t id) {
    for (keel_evidence_frame_t* frame = current_scopes()->ctx_top; frame; frame = frame->prev) {
        const keel_ctx_evidence_t* entry = frame->payload;
        if (entry->type_id == id) return entry->value;
    }
    return NULL;
}

const void* keel_evidence_manager_get(uint64_t slot) { return slot != 0 && slot <= 11 ? evidence_address(slot) : NULL; }

const void* keel_evidence_compiler_get(uint64_t site) {
    return site >= (UINT64_C(1) << 62) && site < (UINT64_C(1) << 63) ? evidence_address(site) : NULL;
}

/* ============================================================
 * Phase A3: CLI args, stderr, exit, and minimal OS File I/O
 * ============================================================ */
static int g_keel_argc = 0;
static char** g_keel_argv = NULL;

void keel_rt_set_args(int argc, char** argv) {
    g_keel_argc = argc;
    g_keel_argv = argv;
}

int64_t keel_argc(void) { return (int64_t)g_keel_argc; }

const char* keel_argv(int64_t idx) {
    if (idx < 0 || idx >= (int64_t)g_keel_argc || !g_keel_argv) return "";
    return g_keel_argv[idx] ? g_keel_argv[idx] : "";
}

void keel_eprintln(const char* s) { fprintf(stderr, "%s\n", s ? s : ""); }

void keel_exit(int64_t code) {
    keel_rt_domain_shutdown();
    exit((int)code);
}

static bool keel_path_is_separator(char c) { return c == '/' || c == '\\'; }

int64_t keel_file_exists(const char* path) {
    if (!path) return 0;
#if defined(_WIN32)
    wchar_t* wide = host_wide(path);
    if (!wide) return 0;
    /* Stage-1 appends "/." to test for a directory. The CRT normalizes
     * that suffix before fopen and opens the resulting path as a file. */
    const size_t len = strlen(path);
    if ((len && keel_path_is_separator(path[len - 1])) ||
        (len >= 2 && path[len - 1] == '.' && keel_path_is_separator(path[len - 2]))) {
        const DWORD attributes = GetFileAttributesW(wide);
        free(wide);
        return attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    }
    FILE* f = _wfopen(wide, L"rb");
    free(wide);
#else
    FILE* f = fopen(path, "rb");
#endif
    if (!f) return 0;
    fclose(f);
    return 1;
}

// Return nonempty data in the active scope, or caller-owned storage
// outside a scope. Missing and empty files still use the empty sentinel.
const char* keel_read_file(const char* path) {
    if (!path) return "";
    FILE* f = fopen(path, "rb");
    if (!f) return "";
    if (fseek(f, 0, SEEK_END) == 0) {
        long sz = ftell(f);
        if (sz > 0 && fseek(f, 0, SEEK_SET) == 0) {
            char* buf = keel_rt_alloc_cstr((size_t)sz);
            if (!buf) { fclose(f); return ""; }
            size_t n = fread(buf, 1, (size_t)sz, f);
            buf[n] = '\0';
            fclose(f);
            return buf;
        }
        (void)fseek(f, 0, SEEK_SET);
    }
    /* Stream zero-length virtual files such as /proc/meminfo and /sys/fs/cgroup files. */
    size_t cap = 4096;
    size_t len = 0;
    char* buf = (char*)malloc(cap);
    if (!buf) { fclose(f); return ""; }
    for (;;) {
        if (len + 1024 >= cap) {
            size_t next_cap = cap * 2;
            char* grown = (char*)realloc(buf, next_cap);
            if (!grown) { free(buf); fclose(f); return ""; }
            buf = grown;
            cap = next_cap;
        }
        size_t n = fread(buf + len, 1, cap - len - 1, f);
        len += n;
        if (n == 0) break;
    }
    fclose(f);
    if (len == 0) {
        free(buf);
        return "";
    }
    buf[len] = '\0';
    /* realloc needs a heap buffer. Publish only the completed read into
     * the scope, including when the file length could not be probed. */
    if (!keel_mem_has_scoped_arena()) return buf;
    char* result = keel_rt_alloc_cstr(len);
    if (result) memcpy(result, buf, len + 1);
    free(buf);
    return result ? result : "";
}

int64_t keel_write_file(const char* path, const char* content) {
    if (!path || !content) return -1;
    FILE* f = fopen(path, "wb");
    if (!f) return -1;
    size_t len = strlen(content);
    size_t w = fwrite(content, 1, len, f);
    if (fclose(f) != 0) return -1;
    return w == len ? 0 : -1;
}

/* Stage-1 CLI helpers. Successful path results are owned by the caller. */
int64_t keel_run_cmd(const char* cmd) {
    if (!cmd) return -1;
    const int rc = system(cmd);
#if defined(_WIN32)
    return rc;
#else
    if (rc == -1) return -1;
    if (WIFEXITED(rc)) return WEXITSTATUS(rc);
    if (WIFSIGNALED(rc)) return 128 + WTERMSIG(rc);
    return -1;
#endif
}

int64_t keel_remove_file(const char* path) {
#if defined(_WIN32)
    return path ? keel_rt_host_unlink(path) : -1;
#else
    return path && remove(path) == 0 ? 0 : -1;
#endif
}

int64_t keel_remove_dir(const char* path) {
    if (!path) return -1;
#if defined(_WIN32)
    wchar_t* wide = host_wide(path);
    if (!wide) return -1;
    const int status = _wrmdir(wide);
    const int error = errno;
    free(wide);
    errno = error;
    return status;
#else
    return rmdir(path);
#endif
}

static size_t keel_path_root_length(const char* path, size_t length) {
    if (length == 0) return 0;
    if (keel_path_is_separator(path[0])) return 1;
    const bool drive = (path[0] >= 'A' && path[0] <= 'Z') || (path[0] >= 'a' && path[0] <= 'z');
    return length >= 3 && drive && path[1] == ':' && keel_path_is_separator(path[2]) ? 3 : 0;
}

static char* keel_path_copy(const char* path, size_t length) {
    char* copy = (char*)malloc(length + 1);
    if (!copy) return NULL;
    memcpy(copy, path, length);
    copy[length] = '\0';
    return copy;
}

const char* keel_path_dirname(const char* path) {
    if (!path) return keel_path_copy(".", 1);
    size_t end = strlen(path);
    const size_t root = keel_path_root_length(path, end);
    while (end > root && keel_path_is_separator(path[end - 1])) --end;
    while (end > root && !keel_path_is_separator(path[end - 1])) --end;
    while (end > root && keel_path_is_separator(path[end - 1])) --end;
    return end == 0 ? keel_path_copy(".", 1) : keel_path_copy(path, end);
}

const char* keel_path_join(const char* a, const char* b) {
    if (!a) a = "";
    if (!b) b = "";
    size_t left = strlen(a);
    const size_t right = strlen(b);
    if (left == 0 || keel_path_root_length(b, right) != 0) return keel_path_copy(b, right);
    if (right == 0) return keel_path_copy(a, left);
    while (left > 0 && keel_path_is_separator(a[left - 1])) --left;
    if (left > SIZE_MAX - right || left + right > SIZE_MAX - 2) return NULL;

    char* path = (char*)malloc(left + right + 2);
    if (!path) return NULL;
    memcpy(path, a, left);
    path[left] = '/';
    memcpy(path + left + 1, b, right + 1);
    return path;
}

const char* keel_path_realpath(const char* path) {
    if (!path || !*path) return "";
#if defined(_WIN32)
    const char* resolved = keel_rt_host_realpath(path);
    if (!*resolved || !keel_mem_has_scoped_arena()) return resolved;
    // This legacy entry returns caller-owned storage even in a scoped arena.
    char* result = keel_path_copy(resolved, strlen(resolved));
#else
    char* result = realpath(path, NULL);
#endif
    return result ? result : "";
}

// Like keel_fs_os_temp_dir, the returned name lives in the current memory
// scope. Without one, a successful result remains caller-owned. Removing
// the directory is a separate responsibility in both cases.
const char* keel_make_temp_dir(const char* prefix) {
    if (!prefix) prefix = "";
    if (strpbrk(prefix, "/\\")) return "";
#if defined(_WIN32)
    const DWORD capacity = MAX_PATH + 1;
    wchar_t root[MAX_PATH + 1];
    const DWORD len = GetTempPathW(capacity, root);
    if (!len || len >= capacity) return "";
    wchar_t* wide_prefix = host_wide(prefix);
    if (!wide_prefix) return "";

    static volatile LONG counter = 0;
    const unsigned long pid = GetCurrentProcessId();
    wchar_t path[MAX_PATH + 1];
    bool created = false;
    for (;;) {
        const unsigned long id = (unsigned long)InterlockedIncrement(&counter);
        const int n = swprintf(path, capacity, L"%ls%ls%lu-%lu", root, wide_prefix, pid, id);
        if (n < 0 || (DWORD)n >= capacity) break;
        created = CreateDirectoryW(path, NULL) != 0;
        if (created || GetLastError() != ERROR_ALREADY_EXISTS) break;
    }
    free(wide_prefix);
    if (!created) return "";

    const int size = host_utf8_size(path);
    char* result = size ? keel_rt_alloc_cstr((size_t)size - 1) : NULL;
    if (!result || !host_utf8_write(path, result, size)) {
        if (!keel_mem_has_scoped_arena()) free(result);
        RemoveDirectoryW(path);
        return "";
    }
    for (char* c = result; *c; ++c) if (*c == '\\') *c = '/';
    return result;
#else
    const char* root = getenv("TMPDIR");
    if (!root || !*root) root = "/tmp";
    const size_t root_len = strlen(root);
    const char* sep = root[root_len - 1] == '/' ? "" : "/";
    const size_t prefix_len = strlen(prefix);
    const size_t suffix_space = sizeof("/XXXXXX");
    if (root_len > SIZE_MAX - suffix_space || prefix_len > SIZE_MAX - suffix_space - root_len) return "";
    const size_t path_size = root_len + prefix_len + suffix_space;
    char* path = keel_rt_alloc_cstr(path_size - 1);
    if (!path) return "";
    snprintf(path, path_size, "%s%s%sXXXXXX", root, sep, prefix);
    if (mkdtemp(path)) return path;
    if (!keel_mem_has_scoped_arena()) free(path);
    return "";
#endif
}

#if defined(_WIN32)
typedef struct keel_env_value {
    struct keel_env_value* next;
    char text[];
} keel_env_value_t;

static const char* keel_windows_env_get(const char* name) {
    wchar_t* wide = host_wide_env(name);
    if (!wide) return NULL;
    const int size = host_utf8_size(wide);
    keel_env_value_t* value = size > 1 ? malloc(sizeof(*value) + (size_t)size) : NULL;
    const bool converted = value && host_utf8_write(wide, value->text, size);
    free(wide);
    if (!converted) {
        free(value);
        return size == 1 ? "" : NULL;
    }

    /* Foreign Strings borrow these bytes. Keep one immutable copy per value
     * for the life of the process so later lookups cannot invalidate them. */
    static SRWLOCK lock = SRWLOCK_INIT;
    static keel_env_value_t* values;
    AcquireSRWLockExclusive(&lock);
    for (const keel_env_value_t* existing = values; existing; existing = existing->next) {
        if (strcmp(existing->text, value->text) == 0) {
            ReleaseSRWLockExclusive(&lock);
            free(value);
            return existing->text;
        }
    }
    value->next = values;
    values = value;
    ReleaseSRWLockExclusive(&lock);
    return value->text;
}
#endif

const char* keel_rt_host_getenv(const char* name, int64_t* found) {
#if defined(_WIN32)
    const char* value = keel_windows_env_get(name);
#else
    const char* value = name ? getenv(name) : NULL;
#endif
    if (found) *found = value != NULL;
    return value ? value : "";
}

const char* keel_env_get(const char* name) {
#if defined(_WIN32)
    return keel_rt_host_getenv(name, NULL);
#else
    const char* value = name ? getenv(name) : NULL;
    return value ? value : "";
#endif
}
