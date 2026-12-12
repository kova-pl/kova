#ifndef KEEL_RUNTIME_RT_HOTPATCH_H
#define KEEL_RUNTIME_RT_HOTPATCH_H

/*
 * Zero-LLVM pure-C11 target-side W^X hotpatch microkernel (KOV-370).
 * Receives relocated contiguous page-aligned slabs over AF_UNIX UDS using
 * KLHP v1 framing (QUERY_SYMBOLS / RESERVE_SLAB / COMMIT_SLAB / RETIRE_SLAB),
 * enforces strict PROT_NONE -> RW -> RX/RO W^X permissions, registers DWARF
 * .eh_frame unwind frames, atomically updates pinned function slots & epoch,
 * and reclaims retired slabs once SCC active pins drain to zero.
 */

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
#include <atomic>
#define KEEL_HP_ATOMIC(T) std::atomic<T>
extern "C" {
#elif defined(_MSC_VER) && !defined(__clang__)
#define KEEL_HP_ATOMIC(T) volatile T
#else
#include <stdatomic.h>
#define KEEL_HP_ATOMIC(T) _Atomic(T)
#endif

#define KEEL_HP_MAGIC 0x50484C4Bu /* 'KLHP' little-endian */
#define KEEL_HP_MAX_FN_SLOTS 64
#define KEEL_HP_MAX_SLABS 256
#define KEEL_HP_MAX_EXPORTS 64
#define KEEL_HP_MAX_SEGS 16

enum keel_hp_opcode {
    KEEL_HP_OP_QUERY_SYMBOLS = 1,
    KEEL_HP_OP_RESERVE_SLAB  = 2,
    KEEL_HP_OP_COMMIT_SLAB   = 3,
    KEEL_HP_OP_RETIRE_SLAB   = 4,
    KEEL_HP_OP_STAGE_IMAGE   = 5,
    KEEL_HP_OP_COMMIT_IMAGE  = 6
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

typedef struct keel_hp_export_sym {
    char name[64];
    uint64_t addr;
} keel_hp_export_sym_t;

typedef struct keel_hp_direct_slot {
    KEEL_HP_ATOMIC(uintptr_t) entry;
    KEEL_HP_ATOMIC(uintptr_t) readers;
} keel_hp_direct_slot_t;

typedef struct keel_hp_slab {
    uint32_t slab_id;
    uint8_t active;
    uint8_t committed;
    uint8_t retired_pending;
    void *base;
    size_t total_bytes;
    uintptr_t eh_frame_addr;
    size_t eh_frame_size;
    KEEL_HP_ATOMIC(int32_t) scc_refcount;
} keel_hp_slab_t;

typedef struct keel_dev_ctx {
    KEEL_HP_ATOMIC(uintptr_t) fn_slots[KEEL_HP_MAX_FN_SLOTS];
    uint32_t slot_slab_id[KEEL_HP_MAX_FN_SLOTS];
    KEEL_HP_ATOMIC(uint64_t) epoch;
    int listen_fd;
    int client_fd, lock_fd;
    uint32_t in_flight_slab_id;
    uint32_t next_slab_id;
    uint32_t export_count;
    uint32_t reclaimed_slabs_count;
    keel_hp_direct_slot_t *direct_slot;
    uint32_t direct_index;
    keel_hp_export_sym_t exports[KEEL_HP_MAX_EXPORTS];
    keel_hp_slab_t slabs[KEEL_HP_MAX_SLABS];
} keel_dev_ctx_t;

int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path);
void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path);
int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr);
int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms);
uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx);
int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id);
uintptr_t keel_hp_slot_entry(const keel_dev_ctx_t *ctx, uint32_t slot_idx);
#if defined(__linux__) && defined(__x86_64__)
struct keel_cleanup_node;
void keel_hp_direct_push_reader(struct keel_cleanup_node *node, keel_hp_direct_slot_t *slot);
void keel_hp_direct_pop_reader(struct keel_cleanup_node *node);
int keel_hp_direct_start(keel_hp_direct_slot_t *slot, const char *path, uint32_t index,
                         const keel_hp_export_sym_t *exports);
void keel_hp_direct_stop(void);
#endif

/* Host-side zero-LLVM ELF64 x86_64 single-object UDS relocator & committer.
 * Returns 0 on commit, nonzero on unavailable listener or relocation error. */
int32_t keel_rt_hotpatch_object_uds(const char *object_path, const char *uds_socket_path,
                                    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
                                    uint64_t *out_entry_addr, uint64_t *out_epoch, char *err_buf, size_t err_cap);

#ifdef __cplusplus
}
#endif

#endif /* KEEL_RUNTIME_RT_HOTPATCH_H */
