#ifdef NDEBUG
#undef NDEBUG
#endif

#if !defined(_WIN32)
#define _WIN32 1
#define _M_X64 1
#define KEEL_HP_WIN_HEADERS_PROVIDED 1
#define KEEL_HP_WIN_MOCK_HOST 1
#endif

#include <assert.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(KEEL_HP_WIN_MOCK_HOST)

/* Minimal Win64 API surface for exercising the real _WIN32 rt_hotpatch.c path
 * on POSIX hosts with strict W^X, ordering, SEH, and failure-injection checks. */
typedef int BOOL;
typedef uint32_t DWORD;
typedef uint64_t DWORD64;
typedef void *HANDLE;
typedef void *LPVOID;
typedef const void *LPCVOID;
typedef size_t SIZE_T;

#define TRUE 1
#define FALSE 0
#define MEM_COMMIT 0x00001000u
#define MEM_RESERVE 0x00002000u
#define MEM_RELEASE 0x00008000u
#define PAGE_READONLY 0x02u
#define PAGE_READWRITE 0x04u
#define PAGE_EXECUTE_READ 0x20u
#define PAGE_EXECUTE_READWRITE 0x40u

typedef struct _SYSTEM_INFO {
    DWORD dwPageSize;
} SYSTEM_INFO;

typedef struct _RUNTIME_FUNCTION {
    DWORD BeginAddress;
    DWORD EndAddress;
    DWORD UnwindData;
} RUNTIME_FUNCTION, *PRUNTIME_FUNCTION;

enum mock_op {
    OP_ALLOC = 1,
    OP_PROTECT,
    OP_FLUSH,
    OP_ADD_FT,
    OP_DEL_FT,
    OP_FREE
};

typedef struct {
    int op;
    void *addr;
    size_t len;
    DWORD param;
    DWORD64 base64;
} mock_event_t;

static mock_event_t g_events[256];
static size_t g_event_count = 0;
static int g_rwx_seen = 0;
static int g_fail_alloc = 0;
static int g_fail_protect_at = -1;
static int g_protect_calls = 0;
static int g_fail_flush = 0;
static int g_fail_add_ft = 0;
static int g_live_allocs = 0;
static int g_live_fts = 0;
static PRUNTIME_FUNCTION g_last_ft = NULL;
static DWORD g_last_ft_count = 0;
static DWORD64 g_last_ft_base = 0;
static uintptr_t g_mock_base_hint = 0;

static void record_event(int op, void *addr, size_t len, DWORD param, DWORD64 base64) {
    assert(g_event_count < (sizeof(g_events) / sizeof(g_events[0])));
    g_events[g_event_count].op = op;
    g_events[g_event_count].addr = addr;
    g_events[g_event_count].len = len;
    g_events[g_event_count].param = param;
    g_events[g_event_count].base64 = base64;
    g_event_count++;
}

static void reset_mock(void) {
    memset(g_events, 0, sizeof(g_events));
    g_event_count = 0;
    g_rwx_seen = 0;
    g_fail_alloc = 0;
    g_fail_protect_at = -1;
    g_protect_calls = 0;
    g_fail_flush = 0;
    g_fail_add_ft = 0;
    g_last_ft = NULL;
    g_last_ft_count = 0;
    g_last_ft_base = 0;
}

static void GetSystemInfo(SYSTEM_INFO *info) {
    info->dwPageSize = 4096u;
}

static HANDLE GetCurrentProcess(void) {
    return (HANDLE)(uintptr_t)0x1234u;
}

static LPVOID VirtualAlloc(LPVOID addr, SIZE_T size, DWORD alloc_type, DWORD protect) {
    (void)addr;
    assert(alloc_type == (MEM_COMMIT | MEM_RESERVE));
    if (protect == PAGE_EXECUTE_READWRITE) g_rwx_seen = 1;
    assert(protect == PAGE_READWRITE);
    if (g_fail_alloc) return NULL;
    void *p = NULL;
    if (posix_memalign(&p, 4096u, size) != 0 || !p) return NULL;
    memset(p, 0, size);
    g_live_allocs++;
    g_mock_base_hint = (uintptr_t)p;
    record_event(OP_ALLOC, p, size, protect, 0);
    return p;
}

static BOOL VirtualProtect(LPVOID addr, SIZE_T size, DWORD new_protect, DWORD *old_protect) {
    if (new_protect == PAGE_EXECUTE_READWRITE) g_rwx_seen = 1;
    assert(new_protect == PAGE_EXECUTE_READ || new_protect == PAGE_READONLY ||
           new_protect == PAGE_READWRITE);
    if (old_protect) *old_protect = PAGE_READWRITE;
    int idx = g_protect_calls++;
    record_event(OP_PROTECT, addr, size, new_protect, 0);
    if (g_fail_protect_at >= 0 && idx == g_fail_protect_at) return FALSE;
    return TRUE;
}

static BOOL FlushInstructionCache(HANDLE proc, LPCVOID base, SIZE_T size) {
    assert(proc == (HANDLE)(uintptr_t)0x1234u);
    record_event(OP_FLUSH, (void *)base, size, 0, 0);
    if (g_fail_flush) return FALSE;
    return TRUE;
}

static BOOL RtlAddFunctionTable(PRUNTIME_FUNCTION funcs, DWORD count, DWORD64 base) {
    record_event(OP_ADD_FT, (void *)funcs, (size_t)count * sizeof(RUNTIME_FUNCTION), count, base);
    if (g_fail_add_ft) return FALSE;
    g_live_fts++;
    g_last_ft = funcs;
    g_last_ft_count = count;
    g_last_ft_base = base;
    return TRUE;
}

static BOOL RtlDeleteFunctionTable(PRUNTIME_FUNCTION funcs) {
    record_event(OP_DEL_FT, (void *)funcs, 0, 0, 0);
    assert(g_live_fts > 0);
    g_live_fts--;
    return TRUE;
}

static BOOL VirtualFree(LPVOID addr, SIZE_T size, DWORD free_type) {
    assert(size == 0);
    assert(free_type == MEM_RELEASE);
    record_event(OP_FREE, addr, size, free_type, 0);
    assert(g_live_allocs > 0);
    g_live_allocs--;
    free(addr);
    return TRUE;
}

#include "../../runtime/native/rt_hotpatch.c"

static void build_two_page_image(uint8_t img[8192], keel_hp_seg_desc_t segs[2],
                                 keel_hp_pair_t *pair, uint32_t slot_id,
                                 keel_hp_win_reloc_t relocs[3],
                                 keel_hp_win_unwind_t *unwind) {
    memset(img, 0, 8192);
    /* Minimal x86-64 code: mov eax, 42; ret */
    const uint8_t code[] = {0xb8, 0x2a, 0x00, 0x00, 0x00, 0xc3};
    memcpy(img, code, sizeof(code));
    /* Minimal valid Win64 UNWIND_INFO (version 1, 0 prolog, 0 codes, 0 frame reg). */
    img[4112] = 0x01;

    segs[0] = (keel_hp_seg_desc_t){0u, 4096u, KEEL_HP_PROT_RX, 0u};
    segs[1] = (keel_hp_seg_desc_t){4096u, 4096u, KEEL_HP_PROT_RO, 0u};
    *pair = (keel_hp_pair_t){slot_id, 0u, 0u};

    /* Patch RUNTIME_FUNCTION { BeginAddress, EndAddress, UnwindData } via IMAGE_REL32. */
    relocs[0] = (keel_hp_win_reloc_t){4096u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                      KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 0u, 0};
    relocs[1] = (keel_hp_win_reloc_t){4100u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                      KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, sizeof(code), 0};
    relocs[2] = (keel_hp_win_reloc_t){4104u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                      KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 4112u, 0};
    *unwind = (keel_hp_win_unwind_t){4096u, 1u, 4112u, 8u};
}

static void test_win64_init_and_exports(void) {
    keel_dev_ctx_t ctx;
    assert(keel_hp_init(NULL, NULL) == -1);
    assert(keel_hp_init(&ctx, NULL) == 0);
    assert(ctx.page_size == 4096u);
    assert(ctx.wx_mode == KEEL_HP_ANON_WX);
    assert(ctx.listen_fd == -1);
    assert(keel_hp_poll_once(&ctx, 10) == -1);

    assert(keel_hp_register_export(&ctx, NULL, 123) == -1);
    assert(keel_hp_register_export(&ctx, "", 123) == -1);
    assert(keel_hp_register_export(&ctx, "zero", 0) == -1);
    char too_long[80];
    memset(too_long, 'a', sizeof(too_long) - 1);
    too_long[sizeof(too_long) - 1] = '\0';
    assert(keel_hp_register_export(&ctx, too_long, 123) == -1);
    assert(keel_hp_register_export(&ctx, "helper_fn", 0x401000u) == 0);
    assert(ctx.export_count == 1u);

    keel_hp_shutdown(&ctx, NULL);
    keel_hp_shutdown(&ctx, NULL);
}

static void test_win64_wx_ordering_and_seh_lifecycle(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[5];
    keel_hp_win_unwind_t unwind;
    uint32_t sid1 = 0, sid2 = 0;
    uint64_t ep1 = 0, ep2 = 0;
    void *base1 = NULL, *base2 = NULL;

    reset_mock();
    assert(keel_hp_init(&ctx, NULL) == 0);
    build_two_page_image(img, segs, &pair, 3u, relocs, &unwind);
    /* Add REL32 (to offset 64 inside image) and ABS64 relocs into RO page. */
    relocs[3] = (keel_hp_win_reloc_t){4128u, KEEL_HP_WIN_RELOC_REL32,
                                      KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 64u, 0};
    relocs[4] = (keel_hp_win_reloc_t){4136u, KEEL_HP_WIN_RELOC_ABS64,
                                      0u, 0u, 0x1122334455667788ULL, 4};
    keel_hp_win_commit_t req = {
        .transaction = 100u,
        .image = img,
        .total_bytes = sizeof(img),
        .segs = segs,
        .num_segs = 2u,
        .num_pairs = 1u,
        .pairs = &pair,
        .relocs = relocs,
        .num_relocs = 5u,
        .unwind = unwind,
    };

    assert(keel_hp_win_commit_slab(&ctx, &req, &sid1, &ep1, &base1) == KEEL_HP_OK);
    assert(sid1 == 1u && ep1 == 1u && base1 != NULL);
    assert(g_rwx_seen == 0);
    assert(keel_hp_slot_entry(&ctx, 3u) == (uintptr_t)base1);
    assert(ctx.mapped_bytes == sizeof(img));
    assert(g_live_allocs == 1 && g_live_fts == 1);

    /* Verify exact W^X -> Flush -> RtlAddFunctionTable ordering. */
    assert(g_event_count == 5u);
    assert(g_events[0].op == OP_ALLOC && g_events[0].param == PAGE_READWRITE);
    assert(g_events[1].op == OP_PROTECT && g_events[1].addr == base1 &&
           g_events[1].len == 4096u && g_events[1].param == PAGE_EXECUTE_READ);
    assert(g_events[2].op == OP_PROTECT && g_events[2].addr == (uint8_t *)base1 + 4096u &&
           g_events[2].len == 4096u && g_events[2].param == PAGE_READONLY);
    assert(g_events[3].op == OP_FLUSH && g_events[3].addr == base1 && g_events[3].len == 4096u);
    assert(g_events[4].op == OP_ADD_FT && g_events[4].addr == (uint8_t *)base1 + 4096u &&
           g_events[4].param == 1u && g_events[4].base64 == (DWORD64)(uintptr_t)base1);

    /* Verify applied relocations. */
    uint32_t begin_rva = 0, end_rva = 0, unwind_rva = 0;
    int32_t rel32 = 0;
    uint64_t abs64 = 0;
    memcpy(&begin_rva, (uint8_t *)base1 + 4096u, 4u);
    memcpy(&end_rva, (uint8_t *)base1 + 4100u, 4u);
    memcpy(&unwind_rva, (uint8_t *)base1 + 4104u, 4u);
    memcpy(&rel32, (uint8_t *)base1 + 4128u, 4u);
    memcpy(&abs64, (uint8_t *)base1 + 4136u, 8u);
    assert(begin_rva == 0u && end_rva == 6u && unwind_rva == 4112u);
    assert(rel32 == (int32_t)(64 - (4128 + 4)));
    assert(abs64 == 0x112233445566778CULL);

    /* Duplicate transaction must be rejected without mutating state. */
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_live_allocs == 1 && g_live_fts == 1);

    /* Pin slab 1 and publish slab 2 replacing slot 3. */
    uint32_t pin1 = keel_hp_pin_slot_scc(&ctx, 3u);
    assert(pin1 == sid1);
    reset_mock();
    req.transaction = 101u;
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid2, &ep2, &base2) == KEEL_HP_OK);
    assert(sid2 == 2u && ep2 == 2u && base2 != NULL && base2 != base1);
    assert(keel_hp_slot_entry(&ctx, 3u) == (uintptr_t)base2);
    /* Slab 1 stays mapped and registered while pinned. */
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(g_live_allocs == 2 && g_live_fts == 2);

    /* Releasing pin1 must call RtlDeleteFunctionTable BEFORE VirtualFree. */
    reset_mock();
    assert(keel_hp_release_slab_scc(&ctx, pin1) == 1);
    assert(ctx.reclaimed_slabs_count == 1u);
    assert(ctx.mapped_bytes == sizeof(img));
    assert(g_live_allocs == 1 && g_live_fts == 1);
    assert(g_event_count == 2u);
    assert(g_events[0].op == OP_DEL_FT && g_events[0].addr == (uint8_t *)base1 + 4096u);
    assert(g_events[1].op == OP_FREE && g_events[1].addr == base1);

    /* Explicitly retire slab 2: unpublishes slot 3 first, then DEL_FT -> FREE. */
    reset_mock();
    assert(keel_hp_win_retire_slab(&ctx, sid2) == 1);
    assert(keel_hp_slot_entry(&ctx, 3u) == 0u);
    assert(ctx.reclaimed_slabs_count == 2u);
    assert(ctx.mapped_bytes == 0u);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(g_event_count == 2u);
    assert(g_events[0].op == OP_DEL_FT && g_events[0].addr == (uint8_t *)base2 + 4096u);
    assert(g_events[1].op == OP_FREE && g_events[1].addr == base2);

    keel_hp_shutdown(&ctx, NULL);
}

static void test_win64_zero_unwind_entries(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[4096];
    memset(img, 0xc3, sizeof(img));
    keel_hp_seg_desc_t seg = {0u, 4096u, KEEL_HP_PROT_RX, 0u};
    keel_hp_pair_t pair = {0u, 0u, 0u};
    keel_hp_win_commit_t req = {
        .image = img,
        .total_bytes = sizeof(img),
        .segs = &seg,
        .num_segs = 1u,
        .num_pairs = 1u,
        .pairs = &pair,
        .unwind = {0u, 0u, 0u, 0u},
    };
    uint32_t sid = 0;
    void *base = NULL;

    reset_mock();
    assert(keel_hp_init(&ctx, NULL) == 0);
    /* Inconsistent zero-count unwind metadata must fail closed. */
    req.unwind.xdata_bytes = 4u;
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid, NULL, &base) == KEEL_HP_INVALID);
    assert(g_event_count == 0u);

    req.unwind.xdata_bytes = 0u;
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid, NULL, &base) == KEEL_HP_OK);
    assert(g_rwx_seen == 0);
    assert(g_event_count == 3u);
    assert(g_events[0].op == OP_ALLOC);
    assert(g_events[1].op == OP_PROTECT && g_events[1].param == PAGE_EXECUTE_READ);
    assert(g_events[2].op == OP_FLUSH);
    assert(g_live_fts == 0 && g_live_allocs == 1);

    reset_mock();
    keel_hp_shutdown(&ctx, NULL);
    assert(g_event_count == 1u && g_events[0].op == OP_FREE && g_events[0].addr == base);
    assert(g_live_allocs == 0);
}

static void test_win64_reloc_and_unwind_fail_closed(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid_ok = 0;
    void *base_ok = NULL;

    assert(keel_hp_init(&ctx, NULL) == 0);
    build_two_page_image(img, segs, &pair, 5u, relocs, &unwind);
    keel_hp_win_commit_t base_req = {
        .image = img,
        .total_bytes = sizeof(img),
        .segs = segs,
        .num_segs = 2u,
        .num_pairs = 1u,
        .pairs = &pair,
        .relocs = relocs,
        .num_relocs = 3u,
        .unwind = unwind,
    };
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &base_req, &sid_ok, NULL, &base_ok) == KEEL_HP_OK);
    uintptr_t prev_entry = keel_hp_slot_entry(&ctx, 5u);
    assert(prev_entry == (uintptr_t)base_ok);

    /* 1. IMAGE_REL32 overflow (> UINT32_MAX). */
    keel_hp_win_reloc_t bad_relocs[4];
    memcpy(bad_relocs, relocs, sizeof(relocs));
    bad_relocs[3] = (keel_hp_win_reloc_t){4144u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u,
                                          0x100000000ULL, 0};
    keel_hp_win_commit_t bad_req = base_req;
    bad_req.relocs = bad_relocs;
    bad_req.num_relocs = 4u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[0].op == OP_ALLOC && g_events[1].op == OP_FREE);
    assert(keel_hp_slot_entry(&ctx, 5u) == prev_entry && ctx.epoch == 1u);

    /* 2. IMAGE_REL32 below image base (negative RVA). */
    bad_relocs[3] = (keel_hp_win_reloc_t){4144u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 0u, -1};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 3. REL32 out of signed 32-bit range. */
    bad_relocs[3] = (keel_hp_win_reloc_t){4144u, KEEL_HP_WIN_RELOC_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u,
                                          0x80000000ULL + 4148u, 0};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 4. Unaligned/invalid patch_offset. */
    bad_relocs[3] = (keel_hp_win_reloc_t){8190u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 0u, 0};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 5. Unwind EndAddress beyond RX segment. */
    bad_relocs[1].target = 5000u;
    bad_req.num_relocs = 3u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 6. Unwind BeginAddress >= EndAddress. */
    bad_relocs[1].target = 0u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 7. UnwindData unaligned. */
    bad_relocs[1].target = 6u;
    bad_relocs[2].target = 4113u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    /* 8. .pdata in RW segment rejected before allocation. */
    keel_hp_seg_desc_t rw_segs[2] = {
        {0u, 4096u, KEEL_HP_PROT_RX, 0u},
        {4096u, 4096u, KEEL_HP_PROT_RW, 0u},
    };
    bad_req.segs = rw_segs;
    bad_req.relocs = relocs;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 0u);

    /* Previous slab stayed untouched through every failure. */
    assert(keel_hp_slot_entry(&ctx, 5u) == prev_entry && ctx.epoch == 1u);
    assert(ctx.mapped_bytes == sizeof(img));
    assert(g_live_allocs == 1 && g_live_fts == 1);
    keel_hp_shutdown(&ctx, NULL);
    assert(g_live_allocs == 0 && g_live_fts == 0);
}

static void test_win64_rollback_on_api_failures(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid1 = 0;
    void *base1 = NULL;

    assert(keel_hp_init(&ctx, NULL) == 0);
    build_two_page_image(img, segs, &pair, 9u, relocs, &unwind);
    keel_hp_win_commit_t req = {
        .image = img,
        .total_bytes = sizeof(img),
        .segs = segs,
        .num_segs = 2u,
        .num_pairs = 1u,
        .pairs = &pair,
        .relocs = relocs,
        .num_relocs = 3u,
        .unwind = unwind,
    };
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid1, NULL, &base1) == KEEL_HP_OK);
    uintptr_t prev_entry = keel_hp_slot_entry(&ctx, 9u);

    /* Fail VirtualAlloc. */
    reset_mock();
    g_fail_alloc = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 0u && keel_hp_slot_entry(&ctx, 9u) == prev_entry);

    /* Fail VirtualProtect (RX page). */
    reset_mock();
    g_fail_protect_at = 0;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 3u);
    assert(g_events[0].op == OP_ALLOC && g_events[1].op == OP_PROTECT && g_events[2].op == OP_FREE);
    assert(g_rwx_seen == 0 && keel_hp_slot_entry(&ctx, 9u) == prev_entry);

    /* Fail FlushInstructionCache. */
    reset_mock();
    g_fail_flush = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 5u && g_events[3].op == OP_FLUSH && g_events[4].op == OP_FREE);
    assert(keel_hp_slot_entry(&ctx, 9u) == prev_entry);

    /* Fail RtlAddFunctionTable. */
    reset_mock();
    g_fail_add_ft = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 6u && g_events[4].op == OP_ADD_FT && g_events[5].op == OP_FREE);
    assert(keel_hp_slot_entry(&ctx, 9u) == prev_entry);

    assert(ctx.epoch == 1u && ctx.mapped_bytes == sizeof(img));
    assert(g_live_allocs == 1 && g_live_fts == 1);
    keel_hp_shutdown(&ctx, NULL);
    assert(g_live_allocs == 0 && g_live_fts == 0);
}

static void test_win64_direct_slot_and_multislot_quiesce(void) {
    keel_dev_ctx_t ctx;
    keel_hp_direct_slot_t dslot;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pairs[2];
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid1 = 0, sid2 = 0, sid3 = 0;
    void *base1 = NULL, *base2 = NULL, *base3 = NULL;

    memset(&dslot, 0, sizeof(dslot));
    assert(keel_hp_init(&ctx, NULL) == 0);
    ctx.direct_slot = &dslot;
    ctx.direct_index = 1u;

    build_two_page_image(img, segs, &pairs[0], 1u, relocs, &unwind);
    pairs[1] = (keel_hp_pair_t){2u, 0u, 0u};
    keel_hp_win_commit_t req = {
        .image = img,
        .total_bytes = sizeof(img),
        .segs = segs,
        .num_segs = 2u,
        .num_pairs = 2u,
        .pairs = pairs,
        .relocs = relocs,
        .num_relocs = 3u,
        .unwind = unwind,
    };

    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid1, NULL, &base1) == KEEL_HP_OK);
    assert(atomic_load(&dslot.entry) == (uintptr_t)base1);

    /* Replace only slot 1 with slab 2: slab 1 stays alive because slot 2 still uses it. */
    req.num_pairs = 1u;
    req.pairs = &pairs[0];
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid2, NULL, &base2) == KEEL_HP_OK);
    assert(atomic_load(&dslot.entry) == (uintptr_t)base2);
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(g_live_allocs == 2 && g_live_fts == 2);

    /* Pin live slot 2 on slab 1, then replace slot 2 with slab 3. */
    uint32_t pin2 = keel_hp_pin_slot_scc(&ctx, 2u);
    assert(pin2 == sid1);
    req.pairs = &pairs[1];
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid3, NULL, &base3) == KEEL_HP_OK);
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(g_live_allocs == 3 && g_live_fts == 3);

    /* Release pin2: slab 1 is reclaimed cleanly. */
    reset_mock();
    assert(keel_hp_release_slab_scc(&ctx, pin2) == 1);
    assert(ctx.reclaimed_slabs_count == 1u);
    assert(g_live_allocs == 2 && g_live_fts == 2);
    assert(g_event_count == 2u && g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);

    /* Simulate active reader on direct_slot during retirement of slab 2. */
    atomic_store(&dslot.readers, 1u);
    reset_mock();
    assert(keel_hp_win_retire_slab(&ctx, sid2) == 0);
    assert(atomic_load(&dslot.entry) == 0u);
    assert(g_event_count == 0u);
    assert(g_live_allocs == 2 && g_live_fts == 2);

    /* Once reader drains, shutdown unregisters and frees both remaining slabs. */
    atomic_store(&dslot.readers, 0u);
    reset_mock();
    keel_hp_shutdown(&ctx, NULL);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(ctx.reclaimed_slabs_count == 3u);
    assert(g_event_count == 4u);
    assert(g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);
    assert(g_events[2].op == OP_DEL_FT && g_events[3].op == OP_FREE);
}

int main(void) {
    test_win64_init_and_exports();
    test_win64_wx_ordering_and_seh_lifecycle();
    test_win64_zero_unwind_entries();
    test_win64_reloc_and_unwind_fail_closed();
    test_win64_rollback_on_api_failures();
    test_win64_direct_slot_and_multislot_quiesce();
    printf("PASS test_rt_hotpatch_win64 (W^X RW->RX, FlushICache, RtlAdd/DeleteFunctionTable, rollback, quiesce)\n");
    return 0;
}

#else /* Real Windows build */

#include "kova/runtime/rt_hotpatch.h"

int main(void) {
    keel_dev_ctx_t ctx;
    assert(keel_hp_init(&ctx, NULL) == 0);
    assert(ctx.page_size > 0 && ctx.wx_mode == KEEL_HP_ANON_WX);
    keel_hp_shutdown(&ctx, NULL);
    printf("PASS test_rt_hotpatch_win64 (native Windows init/shutdown)\n");
    return 0;
}

#endif
