/* Runtime-core fallbacks used only by seed and bootstrap links that omit
 * libkova_rt_core. The final Stage-1 executable supplies these symbols from
 * the real runtime archive. */
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#if defined(__GNUC__) || defined(__clang__)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

/* The bootstrap recorder references these hooks before libkova_rt_core
 * exists. The public compiler links without this seed archive. */
#if defined(__GNUC__) || defined(__clang__)
#define SEED_WEAK __attribute__((weak))
#else
#define SEED_WEAK
#endif

SEED_WEAK void kova_obs_install(uintptr_t cell, uint32_t elevated);
void kova_obs_install(uintptr_t cell, uint32_t elevated) {
    (void)cell;
    (void)elevated;
}

SEED_WEAK void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason);
void kova_obs_manager(uint16_t kind, uint32_t loc, uint64_t arena,
    uint64_t ledger, uint64_t bytes, uint8_t reason) {
    (void)kind;
    (void)loc;
    (void)arena;
    (void)ledger;
    (void)bytes;
    (void)reason;
}

/* The ring uses this address to identify arena retirement events. */
SEED_WEAK void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live);
void keel_mem_warn_arena_bloat(uintptr_t label, int64_t used, int64_t live) {
    (void)label;
    (void)used;
    (void)live;
}

/* Stage-1 can reference scheduler entry points while the runtime core archive
 * is intentionally absent from the seed link.  The seed cannot execute these
 * operations, so fail through the same result convention as other bootstrap
 * scheduler stubs. */
SEED_WEAK int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg);
int64_t keel_vthread_spawn_dispatch(int64_t manager, int64_t entry, int64_t arg) {
    (void)manager;
    (void)entry;
    (void)arg;
    return -1;
}

SEED_WEAK void keel_vthread_call_entry(int64_t entry, int64_t arg);
void keel_vthread_call_entry(int64_t entry, int64_t arg) {
    (void)entry;
    (void)arg;
}

SEED_WEAK int64_t keel_vthread_active(int64_t manager);
int64_t keel_vthread_active(int64_t manager) {
    (void)manager;
    return 0;
}

SEED_WEAK bool keel_vthread_is_registered(int64_t manager);
bool keel_vthread_is_registered(int64_t manager) {
    (void)manager;
    return false;
}

SEED_WEAK int64_t keel_tcp_listen_addr(const char* host, int64_t port);
int64_t keel_tcp_listen_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

SEED_WEAK int64_t keel_tcp_connect_addr(const char* host, int64_t port);
int64_t keel_tcp_connect_addr(const char* host, int64_t port) {
    (void)host;
    (void)port;
    return -1;
}

SEED_WEAK int64_t keel_net_local_port(int64_t fd);
int64_t keel_net_local_port(int64_t fd) {
    (void)fd;
    return -1;
}

SEED_WEAK void keel_obs_log_stop(void);
void keel_obs_log_stop(void) {}

SEED_WEAK void keel_obs_log_drain(int64_t line, int64_t scratch);
void keel_obs_log_drain(int64_t line, int64_t scratch) {
    (void)line;
    (void)scratch;
}

SEED_WEAK uintptr_t keel_sync_resource_lock(uintptr_t owner);
uintptr_t keel_sync_resource_lock(uintptr_t owner) {
    (void)owner;
    return 0;
}

SEED_WEAK void keel_sync_resource_unlock(uintptr_t source);
void keel_sync_resource_unlock(uintptr_t source) {
    (void)source;
}
