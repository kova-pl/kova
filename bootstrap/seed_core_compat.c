/* Bootstrap-only runtime services for the portable seed and the first
 * Stage-1 link. The seed calls keel_cap_require directly. It also starts the
 * native default domain and reaches scoped I/O, allocation and fatal handling
 * through the C runtime. The published compiler and runtime use runtime/core. */
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_test.h"

#include <stdlib.h>
#include <string.h>
#include <time.h>

static atomic_flag kova_seed_domain_gate = ATOMIC_FLAG_INIT;

static void kova_seed_domain_lock(void) {
    while (atomic_flag_test_and_set_explicit(&kova_seed_domain_gate, memory_order_acquire)) {}
}

static void kova_seed_domain_unlock(void) {
    atomic_flag_clear_explicit(&kova_seed_domain_gate, memory_order_release);
}

static void kova_seed_slot_cleanup(void* ctx, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_scoped_slot_t* slot = ctx;
    if (slot->dispose) slot->dispose(slot);
}

static keel_scoped_slot_t* kova_seed_slot_find(keel_scoped_slot_id_t id) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (!node->armed || node->fn != kova_seed_slot_cleanup) continue;
        keel_scoped_slot_t* slot = node->ctx;
        if (slot->id == id) return slot;
    }
    return NULL;
}

void keel_scoped_slot_push(keel_scoped_slot_t* slot, keel_scoped_slot_id_t id,
                           const void* value, void (*dispose)(keel_scoped_slot_t*)) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node == &slot->cleanup) keel_rt_fatal_trap("scoped slot already active");
    }
    slot->id = id;
    slot->value = value;
    slot->dispose = dispose;
    keel_cleanup_push(&slot->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, kova_seed_slot_cleanup, slot);
}

void keel_scoped_slot_pop(keel_scoped_slot_t* slot) {
    if (kova_seed_slot_find(slot->id) != slot) keel_rt_fatal_trap("scoped slot pop out of order");
    keel_cleanup_remove(&slot->cleanup);
    kova_seed_slot_cleanup(slot, KEEL_CLEANUP_NORMAL);
}

const void* keel_scoped_slot_current(keel_scoped_slot_id_t id) {
    keel_scoped_slot_t* slot = kova_seed_slot_find(id);
    return slot ? slot->value : NULL;
}

keel_attenuation_cap_t keel_cap_current(void) {
    const keel_domain_t* domain = keel_current_frame()->domain;
    keel_attenuation_cap_t ceiling = domain ? domain->capability_ceiling
                                           : (keel_attenuation_cap_t){UINT64_MAX};
    const keel_attenuation_cap_t* scoped = keel_scoped_slot_current(KEEL_SCOPED_SLOT_CAPABILITY);
    if (scoped) ceiling.mask &= scoped->mask;
    if (keel_scoped_slot_current(KEEL_SCOPED_SLOT_NET_EGRESS)) {
        ceiling.mask &= ~(uint64_t)KEEL_CAP_UNRESTRICTED_EGRESS;
    }
    return ceiling;
}

keel_attenuation_cap_t keel_cap_snapshot(void) {
    keel_attenuation_cap_t cap = keel_cap_current();
    if (!(cap.mask & KEEL_CAP_UNRESTRICTED_EGRESS)) {
        cap.mask &= ~(uint64_t)KEEL_CAP_NET_EGRESS;
    }
    return cap;
}

void keel_cap_scope_push(keel_cap_scope_t* scope, keel_attenuation_cap_t captured) {
    scope->previous = keel_cap_current();
    scope->effective.mask = captured.mask & scope->previous.mask;
    keel_scoped_slot_push(&scope->slot, KEEL_SCOPED_SLOT_CAPABILITY, &scope->effective, NULL);
}

void keel_cap_scope_pop(keel_cap_scope_t* scope) {
    keel_scoped_slot_pop(&scope->slot);
}

bool keel_cap_require(uint64_t bit) {
    return (keel_cap_current().mask & bit) == bit;
}

void keel_domain_boot(keel_domain_t* dom, uint64_t domain_id, int64_t budget_bytes, uint64_t rng_seed) {
    memset(dom, 0, sizeof(*dom));
    dom->capability_ceiling.mask = UINT64_MAX;
    dom->domain_id = domain_id;
    dom->rng_seed = rng_seed ? rng_seed : UINT64_C(0x517cc1b727220a95);
    dom->root_budget_bytes = budget_bytes;
    atomic_init(&dom->budget_ledger.used, 0);
    atomic_init(&dom->budget_ledger.direct_used, 0);
    dom->budget_ledger.limit = budget_bytes > 0 ? budget_bytes : INT64_MAX;
    dom->accepting_tasks = true;
}

bool keel_domain_on_shutdown(keel_domain_t* dom, keel_shutdown_phase_t phase,
                             keel_shutdown_fn fn, void* ctx) {
    if (!dom || !fn || phase < KEEL_SHUTDOWN_CLOSE_ADMISSION ||
        phase > KEEL_SHUTDOWN_DESTROY_ROOT_MEM) return false;
    kova_seed_domain_lock();
    bool added = dom->accepting_tasks &&
                 dom->shutdown_hook_count < KEEL_DOMAIN_MAX_SHUTDOWN_HOOKS;
    if (added) {
        size_t i = dom->shutdown_hook_count++;
        dom->shutdown_hooks[i].phase = phase;
        dom->shutdown_hooks[i].fn = fn;
        dom->shutdown_hooks[i].ctx = ctx;
    }
    kova_seed_domain_unlock();
    return added;
}

void keel_domain_shutdown(keel_domain_t* dom) {
    if (!dom) return;
    kova_seed_domain_lock();
    bool first = dom->accepting_tasks;
    dom->accepting_tasks = false;
    kova_seed_domain_unlock();
    if (!first) return;

    for (keel_shutdown_phase_t phase = KEEL_SHUTDOWN_CLOSE_ADMISSION;
         phase <= KEEL_SHUTDOWN_DESTROY_ROOT_MEM; ++phase) {
        for (size_t i = 0; i < dom->shutdown_hook_count; ++i) {
            if (dom->shutdown_hooks[i].phase == phase) {
                dom->shutdown_hooks[i].fn(dom, phase, dom->shutdown_hooks[i].ctx);
            }
        }
        if (phase == KEEL_SHUTDOWN_DESTROY_ROOT_MEM) {
            kova_seed_domain_lock();
            dom->budget_users = (UINT32_C(1) << 31);
            dom->used_budget_bytes = 0;
            kova_seed_domain_unlock();
        }
        dom->shutdown_phases[dom->shutdown_count++] = phase;
    }
}

enum { FATAL_EMPTY, FATAL_READY, FATAL_EMITTED };
static _Atomic unsigned int kova_seed_fatal_state;
static _Atomic(keel_os_thread_id_t) kova_seed_fatal_owner;
static keel_fatal_packet_t kova_seed_fatal_packet;

static void kova_seed_fatal_copy(char* dst, size_t capacity, const char* src) {
    size_t i = 0;
    if (src) {
        while (i + 1 < capacity && src[i]) {
            dst[i] = src[i];
            ++i;
        }
    }
    dst[i] = '\0';
}

static bool kova_seed_record_fatal(const char* kind, const char* message, const keel_trap_info_t* info,
                         uint64_t domain_id, uint64_t task_id) {
    keel_os_thread_id_t tid = keel_os_thread_id();
    keel_os_thread_id_t expected = 0;
    if (!atomic_compare_exchange_strong_explicit(&kova_seed_fatal_owner, &expected, tid,
                                                  memory_order_relaxed, memory_order_relaxed)) return false;
    kova_seed_fatal_copy(kova_seed_fatal_packet.kind, sizeof(kova_seed_fatal_packet.kind), kind);
    kova_seed_fatal_copy(kova_seed_fatal_packet.message, sizeof(kova_seed_fatal_packet.message), message);
    kova_seed_fatal_packet.domain_id = domain_id;
    _Static_assert(sizeof(tid) <= sizeof(kova_seed_fatal_packet.thread_id), "unsupported OS thread ID width");
    memcpy(&kova_seed_fatal_packet.thread_id, &tid, sizeof(tid));
    kova_seed_fatal_packet.task_id = task_id;
    kova_seed_fatal_packet.timestamp_ns = keel_monotonic_now_ns();
    if (info) {
        kova_seed_fatal_packet.trap_kind = info->kind;
        uint32_t capacity = sizeof(kova_seed_fatal_packet.pcs) / sizeof(kova_seed_fatal_packet.pcs[0]);
        kova_seed_fatal_packet.pc_count = info->pc_count < capacity ? info->pc_count : capacity;
        memcpy(kova_seed_fatal_packet.pcs, info->pcs, kova_seed_fatal_packet.pc_count * sizeof(info->pcs[0]));
        kova_seed_fatal_packet.holding_shared_lock = info->holding_shared_lock;
    }
    atomic_store_explicit(&kova_seed_fatal_state, FATAL_READY, memory_order_release);
    return true;
}

bool keel_rt_record_fatal_packet(const char* kind, const char* message,
                                 uint64_t domain_id, uint64_t task_id) {
    return kova_seed_record_fatal(kind, message, NULL, domain_id, task_id);
}

bool keel_rt_record_fatal_trap(const char* kind, const keel_trap_info_t* info,
                              uint64_t domain_id, uint64_t task_id) {
    return kova_seed_record_fatal(kind, info->message, info, domain_id, task_id);
}

const keel_fatal_packet_t* keel_rt_get_fatal_packet(void) {
    return atomic_load_explicit(&kova_seed_fatal_state, memory_order_acquire) >= FATAL_READY
        ? &kova_seed_fatal_packet : NULL;
}

void keel_rt_mark_fatal_emitted(void) {
    if (atomic_load_explicit(&kova_seed_fatal_owner, memory_order_relaxed) == keel_os_thread_id() &&
        atomic_load_explicit(&kova_seed_fatal_state, memory_order_relaxed) == FATAL_READY) {
        atomic_store_explicit(&kova_seed_fatal_state, FATAL_EMITTED, memory_order_release);
    }
}

bool keel_rt_wait_fatal_emitted(void) {
    keel_os_thread_id_t owner = atomic_load_explicit(&kova_seed_fatal_owner, memory_order_relaxed);
    if (!owner || owner == keel_os_thread_id()) return false;
    uint64_t start = keel_monotonic_now_ns();
    while (atomic_load_explicit(&kova_seed_fatal_state, memory_order_acquire) != FATAL_EMITTED) {
        if (keel_monotonic_now_ns() - start >= UINT64_C(500000000)) return false;
#if defined(_WIN32)
        Sleep(1);
#else
        nanosleep(&(struct timespec){.tv_nsec = 1000000}, NULL);
#endif
    }
    return true;
}

void keel_rt_enter_shared_write_lock(void) {
    ++keel_current_frame()->shared_write_lock_depth;
}

void keel_rt_exit_shared_write_lock(void) {
    keel_context_frame_t* frame = keel_current_frame();
    if (frame->shared_write_lock_depth > 0) --frame->shared_write_lock_depth;
}

uint64_t keel_test_seed_from_environment(uint64_t seed) {
    const char* value = getenv("KEEL_SIM_SEED");
    if (!value || !*value) return seed;
    uint64_t parsed = 0;
    for (; *value; ++value) {
        if (*value < '0' || *value > '9' || parsed > (UINT64_MAX - (unsigned)(*value - '0')) / 10)
            return seed;
        parsed = parsed * 10 + (unsigned)(*value - '0');
    }
    return parsed;
}

/* Capture starts after the bootstrap compiler links the Kova core. */
void keel_alloc_track_start_from_env(void) {}

void keel_alloc_track_domain_record(const void* resource, uint32_t category, size_t bytes) {
    (void)resource;
    (void)category;
    (void)bytes;
}

void keel_alloc_track_domain_release(const void* resource, uint32_t category) {
    (void)resource;
    (void)category;
}

void keel_alloc_track_domain_transfer(const void* resource, uint32_t category) {
    (void)resource;
    (void)category;
}

#if defined(_MSC_VER) && defined(_M_X64)
/* MSVC resolves references in unused PAL functions before /OPT:REF.
 * The seed never runs the test allocator or legacy drain. Keep these aliases
 * confined to bootstrap links and let real runtime definitions take priority. */
__declspec(noreturn) void kova_seed_unavailable_callback(void) { abort(); }
#pragma comment(linker, "/alternatename:kova_core_test_alloc=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_core_test_resize=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_core_test_realloc=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_core_test_free=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_legacy_drain_ready=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_legacy_drain_deadline_add=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_legacy_drain_deadline_remove=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_legacy_drain_run=kova_seed_unavailable_callback")
#pragma comment(linker, "/alternatename:kova_legacy_task_mgr_stats=kova_seed_unavailable_callback")
#endif
