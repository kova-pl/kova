#ifndef KEEL_HOTPATCH_RT_V2_H
#define KEEL_HOTPATCH_RT_V2_H

/*
 * Zero-LLVM C11 batch transactional hot-patch microkernel (KOV-344 / H-05).
 * Publishes multi-function SCC updates + optional StateRoot layout projections
 * atomically via an immutable Epoch Snapshot Ring so concurrent in-flight
 * backend HTTP/RPC workers and UI frames observe zero torn function tables.
 */

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#include <atomic>
#define KEEL_V2_ATOMIC(T) std::atomic<T>
extern "C" {
#else
#include <stdatomic.h>
#define KEEL_V2_ATOMIC(T) _Atomic(T)
#endif

#define KEEL_HP2_MAGIC 0x3250484Bu /* 'KHP2' */
#define KEEL_HP2_MAX_SLOTS 16
#define KEEL_HP2_RING_CAP 64
#define KEEL_HP2_MAX_EXPORTS 16
#define KEEL_HP2_MAX_SEGS 32

enum keel_hp2_op {
    KEEL_HP2_OP_QUERY_SYMBOLS     = 1,
    KEEL_HP2_OP_RESERVE_SLAB      = 2,
    KEEL_HP2_OP_COMMIT_BATCH      = 3,
    KEEL_HP2_OP_NONATOMIC_CONTROL = 4
};

enum keel_hp2_prot {
    KEEL_HP2_PROT_RO = 1,
    KEEL_HP2_PROT_RW = 2,
    KEEL_HP2_PROT_RX = 3
};

typedef void (*keel_state_projector_fn_t)(const void *old_state, void *new_state);

typedef struct keel_hp2_msg_hdr {
    uint32_t magic;
    uint16_t opcode;
    uint16_t pad;
    uint32_t payload_len;
} keel_hp2_msg_hdr_t;

typedef struct keel_hp2_seg_desc {
    uint64_t page_offset;
    uint64_t page_bytes;
    uint32_t prot_kind;
    uint32_t pad;
} keel_hp2_seg_desc_t;

typedef struct keel_hp2_slot_bind {
    uint32_t slot_index;
    uint32_t pad;
    uint64_t entry_addr;
} keel_hp2_slot_bind_t;

typedef struct keel_hp2_eh_desc {
    uint64_t eh_addr;
    uint64_t eh_size;
} keel_hp2_eh_desc_t;

typedef struct keel_hp2_export {
    char name[64];
    uint64_t addr;
} keel_hp2_export_t;

typedef struct keel_epoch_snap {
    uint64_t epoch;
    uint32_t slab_id;
    uint8_t active;
    uint8_t retired_pending;
    void *slab_base;
    size_t slab_bytes;
    uint32_t eh_count;
    keel_hp2_eh_desc_t ehs[8];
    uintptr_t fn_slots[KEEL_HP2_MAX_SLOTS];
    void *state_ptr;
    size_t state_bytes;
    KEEL_V2_ATOMIC(int32_t) pin_rc;
} keel_epoch_snap_t;

typedef struct keel_hp2_ctx {
    KEEL_V2_ATOMIC(keel_epoch_snap_t *) active_snap;
    int listen_fd;
    int client_fd;
    uint32_t next_slab_id;
    uint32_t export_count;
    uint32_t reclaimed_count;
    /* Pending reservation prior to COMMIT_BATCH */
    uint32_t rsv_slab_id;
    void *rsv_base;
    size_t rsv_bytes;
    keel_hp2_export_t exports[KEEL_HP2_MAX_EXPORTS];
    keel_epoch_snap_t ring[KEEL_HP2_RING_CAP];
} keel_hp2_ctx_t;

int keel_hp2_init(keel_hp2_ctx_t *ctx, const char *uds_path, void *init_state, size_t init_state_bytes);
void keel_hp2_shutdown(keel_hp2_ctx_t *ctx, const char *uds_path);
int keel_hp2_register_export(keel_hp2_ctx_t *ctx, const char *name, uintptr_t addr);
int keel_hp2_poll_once(keel_hp2_ctx_t *ctx, int timeout_ms);
keel_epoch_snap_t *keel_hp2_acquire_epoch(keel_hp2_ctx_t *ctx);
void keel_hp2_release_epoch(keel_hp2_ctx_t *ctx, keel_epoch_snap_t *snap);

#ifdef __cplusplus
}
#endif

#endif /* KEEL_HOTPATCH_RT_V2_H */
