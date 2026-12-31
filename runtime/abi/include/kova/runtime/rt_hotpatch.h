#ifndef KEEL_RUNTIME_RT_HOTPATCH_H
#define KEEL_RUNTIME_RT_HOTPATCH_H

#include <stddef.h>
#include <stdbool.h>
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
/* KHP2 uses the 12-byte msg_hdr below (reserved=0), local little endian.
 * Each response starts with reply, followed by payload_len bytes.
 * HELLO: 16 raw bytes -> hello. RESOLVE: NUL strings -> parallel u64s
 * (zero for unavailable). RESERVE: reserve -> reservation. COMMIT: batch,
 * seg_desc[segments] in page order, pair[count], then the exact slab image.
 * Transaction IDs are nonzero and unique per target. Retries use the same ID.
 * No v1 fallback is permitted on this endpoint. */
#define KEEL_HP_MAGIC_V2 0x3250484bu
#define KEEL_HP_BLOCK_SIZE 4096u
#define KEEL_HP_MAX_SLABS 1024u
#define KEEL_HP_BYTE_LIMIT (64u << 20)
enum keel_hp_status {
    KEEL_HP_OK,
    KEEL_HP_INVALID,
    KEEL_HP_UNAUTHORIZED,
    KEEL_HP_BUDGET_EXCEEDED,
    KEEL_HP_UNSUPPORTED,
    KEEL_HP_TIMEOUT
};
enum keel_hp_wx { KEEL_HP_WX_UNSUPPORTED, KEEL_HP_ANON_WX, KEEL_HP_MAP_JIT };
typedef struct {
    uint32_t status, payload_len;
    uint64_t epoch;
} keel_hp_reply_t;
typedef struct {
    uint32_t page_size, wx_mode;
    uint64_t text_hint_addr;
} keel_hp_hello_t;
typedef struct {
    uint64_t total_bytes, addr_hint;
} keel_hp_reserve_t;
typedef struct {
    uint64_t base;
    uint32_t slab_id, reserved;
} keel_hp_reservation_t;
typedef struct {
    uint64_t transaction;
    uint32_t slab_id, segments, count, reserved;
} keel_hp_batch_t;
typedef struct {
    uint32_t slot_id, reserved;
    uint64_t entry;
} keel_hp_pair_t;

/* Permanent trampoline address and writable cell are distinct. Pool offsets
 * include the final NUL in bounds. UINT32_MAX denotes a non-patchable export. */
typedef struct {
    uint32_t name, module, slot_id, reserved;
    uintptr_t address;
    KEEL_HP_ATOMIC(uintptr_t) * cell;
} keel_hp_symbol_t;
typedef struct {
    uint32_t count, pool_bytes;
    const keel_hp_symbol_t *symbols;
    const char *pool;
} keel_hp_manifest_t;
extern const keel_hp_manifest_t __kova_hp_manifest_v2;
#define KEEL_HP_MAX_SEGS 16

enum keel_hp_opcode {
    KEEL_HP_OP_QUERY_SYMBOLS = 1,
    KEEL_HP_OP_RESERVE_SLAB = 2,
    KEEL_HP_OP_COMMIT_SLAB = 3,
    KEEL_HP_OP_RETIRE_SLAB = 4,
    KEEL_HP_OP_STAGE_IMAGE = 5,
    KEEL_HP_OP_COMMIT_IMAGE = 6,
    KEEL_HP_OP_HELLO = 7,
    KEEL_HP_OP_RESOLVE_SYMBOLS,
    KEEL_HP_OP_COMMIT_BATCH,
    KEEL_HP_OP_ASSET_CHANGED,
    KEEL_HP_OP_PREPARE_RESTART,
    KEEL_HP_OP_RELOAD_STATUS,
    KEEL_HP_OP_WATCH_ASSETS,
    KEEL_HP_OP_RESTORE_STATE
};

enum keel_hp_seg_prot { KEEL_HP_PROT_RO = 1, KEEL_HP_PROT_RW = 2, KEEL_HP_PROT_RX = 3 };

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
    char name[64]; /* Frozen v1 wire record only. */
    uint64_t addr;
} keel_hp_export_sym_t;

typedef struct keel_hp_direct_slot {
    KEEL_HP_ATOMIC(uintptr_t) entry;
    KEEL_HP_ATOMIC(uintptr_t) readers;
} keel_hp_direct_slot_t;

typedef struct keel_hp_slab {
    uint64_t transaction, epoch;
    void *batch_meta;
    size_t meta_bytes;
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
    KEEL_HP_ATOMIC(struct hp_block *) blocks;
    struct hp_export *exports;
    const keel_hp_manifest_t *manifest;
    uint32_t page_size, wx_mode;
    uint64_t owner_uid;
    uint8_t cookie[16], v2, authenticated;
    uint64_t mapped_bytes;
    KEEL_HP_ATOMIC(uint64_t) epoch;
    int listen_fd;
    int client_fd, lock_fd;
    uint32_t in_flight_slab_id;
    uint32_t next_slab_id;
    uint32_t export_count;
    uint32_t reclaimed_slabs_count;
    keel_hp_direct_slot_t *direct_slot;
    uint32_t direct_index;
#if defined(_WIN32)
    /* Opaque SRWLOCK storage (sizeof(SRWLOCK) == sizeof(void *) on Windows). */
    void *win_lock;
    /* Bit 63: shutdown/block-detach gate; bits 0..62: active lock-free lookups. */
    KEEL_HP_ATOMIC(uint64_t) win_lookup_state;
#endif

    keel_hp_slab_t slabs[KEEL_HP_MAX_SLABS];
} keel_dev_ctx_t;

/* SDK bridge. Registrations last for the process. Events are borrowed until
 * return. ASSET_CHANGED and RELOAD_STATUS carry one NUL-terminated string.
 * WATCH_ASSETS(empty) returns NUL-separated globs. PREPARE_RESTART(empty)
 * returns records {u32 key_bytes,u32 value_bytes,key,value} without padding.
 * RESTORE_STATE accepts those records before framework initialization. */
typedef void (*keel_hp_callback_t)(void *closure, void *event);
void *kova_hp_callback_alloc(size_t bytes);
void kova_hp_subscribe(uint32_t opcode, keel_hp_callback_t run, void *closure);
uint64_t kova_hp_epoch(void);
uint64_t kova_hp_event_epoch(void *event);
uint32_t kova_hp_event_count(void *event);
const char *kova_hp_event_text(void *event, uint32_t index, bool module);
void kova_hp_watch(const char *pattern, size_t len);
bool kova_hp_state_put(void *event, const char *key, size_t len, const void *data, size_t bytes);
int64_t kova_hp_state_take(const char *key, size_t len, void *data, size_t capacity);
void kova_hp_auto_bootstrap(void);

int keel_hp_init_v2(keel_dev_ctx_t *, const char *path, const uint8_t cookie[16], const keel_hp_manifest_t *);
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
                                    uint64_t *out_entry_addr, uint64_t *out_epoch, char *err_buf,
                                    size_t err_cap);

#if defined(_WIN32)
enum keel_hp_win_reloc_kind {
    KEEL_HP_WIN_RELOC_IMAGE_REL32 = 1,
    KEEL_HP_WIN_RELOC_REL32 = 2,
    KEEL_HP_WIN_RELOC_ABS64 = 3
};

#define KEEL_HP_WIN_RELOC_TARGET_IMAGE 1u

typedef struct keel_hp_win_reloc {
    uint32_t patch_offset;
    uint32_t kind;
    uint32_t flags;
    uint32_t reserved;
    uint64_t target;
    int64_t addend;
} keel_hp_win_reloc_t;

typedef struct keel_hp_win_unwind {
    uint32_t pdata_offset;
    uint32_t entry_count;
    uint32_t xdata_offset;
    uint32_t xdata_bytes;
} keel_hp_win_unwind_t;

typedef struct keel_hp_win_commit {
    uint64_t transaction;
    const void *image;
    size_t total_bytes;
    const keel_hp_seg_desc_t *segs;
    uint32_t num_segs;
    uint32_t num_pairs;
    const keel_hp_pair_t *pairs;
    const keel_hp_win_reloc_t *relocs;
    uint32_t num_relocs;
    uint32_t pad;
    keel_hp_win_unwind_t unwind;
} keel_hp_win_commit_t;

/* Strict W^X Windows slab commit:
 * VirtualAlloc(PAGE_READWRITE) -> copy/relocate/validate -> VirtualProtect(RX/RO)
 * -> FlushInstructionCache -> RtlAddFunctionTable (x64, if entry_count > 0)
 * -> atomic publication. Fails closed and rolls back on any error. */
int keel_hp_win_commit_slab(keel_dev_ctx_t *ctx, const keel_hp_win_commit_t *req,
                            uint32_t *out_slab_id, uint64_t *out_epoch, void **out_base);

/* Reverse publication for slab_id and reclaim once refcounts/readers quiesce.
 * Returns 1 if reclaimed immediately, 0 if deferred, -1 if slab not found. */
int keel_hp_win_retire_slab(keel_dev_ctx_t *ctx, uint32_t slab_id);
#endif

#ifdef __cplusplus
}
#endif

#endif /* KEEL_RUNTIME_RT_HOTPATCH_H */
