#ifndef KEEL_HOTPATCH_RT_H
#define KEEL_HOTPATCH_RT_H

/*
 * Zero-LLVM pure-C11 hot-patch microkernel embedded in target keel-ui processes.
 * Receives already-relocated contiguous slabs from out-of-process keelc dev
 * (bare LLVMJITLink) over AF_UNIX UDS, enforces strict W^X permissions, registers
 * DWARF .eh_frame unwind records, updates H-01 DevCtx pinned slots atomically,
 * and reclaims superseded slabs via H-04 CodeUnit SCC reference counting.
 */

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#include <atomic>
#define KEEL_ATOMIC(T) std::atomic<T>
extern "C" {
#else
#include <stdatomic.h>
#define KEEL_ATOMIC(T) _Atomic(T)
#endif

#define KEEL_HP_MAGIC 0x50484C4Bu /* 'KLHP' little-endian */
#define KEEL_HP_MAX_FN_SLOTS 64
#define KEEL_HP_MAX_SLABS 256
#define KEEL_HP_MAX_EXPORTS 32
#define KEEL_HP_MAX_SEGS 16

enum keel_hp_opcode {
    KEEL_HP_OP_QUERY_SYMBOLS = 1,
    KEEL_HP_OP_RESERVE_SLAB  = 2,
    KEEL_HP_OP_COMMIT_SLAB   = 3,
    KEEL_HP_OP_RETIRE_SLAB   = 4
};

enum keel_hp_seg_prot {
    KEEL_HP_PROT_RO = 1,
    KEEL_HP_PROT_RW = 2,
    KEEL_HP_PROT_RX = 3
};

typedef struct keel_hp_msg_hdr {
    uint32_t magic;
    uint16_t opcode;
    uint16_t reserved;
    uint32_t payload_len;
} keel_hp_msg_hdr_t;

typedef struct keel_hp_seg_desc {
    uint64_t page_offset;
    uint64_t page_bytes;
    uint32_t prot_kind;
    uint32_t pad;
} keel_hp_seg_desc_t;

typedef struct keel_ui_state_root {
    int64_t counter;
    int64_t badge_accum;
    uint64_t last_patch_pc;
    int64_t last_unwind_depth;
    uint64_t preserved_epochs;
} keel_ui_state_root_t;

typedef int64_t (*keel_ui_patch_fn_t)(keel_ui_state_root_t *state, int64_t delta);

typedef struct keel_hp_export_sym {
    char name[64];
    uint64_t addr;
} keel_hp_export_sym_t;

typedef struct keel_hp_slab {
    uint32_t slab_id;
    uint8_t active;
    uint8_t committed;
    uint8_t retired_pending;
    void *base;
    size_t total_bytes;
    uintptr_t eh_frame_addr;
    size_t eh_frame_size;
    KEEL_ATOMIC(int32_t) scc_refcount;
} keel_hp_slab_t;

typedef struct keel_dev_ctx {
    KEEL_ATOMIC(uintptr_t) fn_slots[KEEL_HP_MAX_FN_SLOTS];
    uint32_t slot_slab_id[KEEL_HP_MAX_FN_SLOTS];
    KEEL_ATOMIC(uint64_t) epoch;
    int listen_fd;
    int client_fd;
    uint32_t in_flight_slab_id;
    uint32_t next_slab_id;
    uint32_t export_count;
    uint32_t reclaimed_slabs_count;
    keel_hp_export_sym_t exports[KEEL_HP_MAX_EXPORTS];
    keel_hp_slab_t slabs[KEEL_HP_MAX_SLABS];
} keel_dev_ctx_t;

int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path);
void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path);
int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr);
int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms);
uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx);
int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id);

#ifdef __cplusplus
}
#endif

#endif /* KEEL_HOTPATCH_RT_H */
