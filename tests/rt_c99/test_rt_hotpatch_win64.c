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

#include <pthread.h>
#include <sched.h>

/* Minimal Win64 API surface for exercising the real _WIN32 rt_hotpatch.c path
 * on POSIX hosts with strict W^X, ordering, SEH, SRWLOCK, and failure checks. */
typedef int BOOL;
typedef uint32_t DWORD;
typedef uint64_t DWORD64;
typedef void *HANDLE;
typedef void *LPVOID;
typedef const void *LPCVOID;
typedef size_t SIZE_T;

typedef struct _SRWLOCK {
    void *Ptr;
} SRWLOCK, *PSRWLOCK;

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

#define MOCK_MAX_SRW 16
static pthread_mutex_t g_srw_table_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t g_srw_pool[MOCK_MAX_SRW];
static int g_srw_inited = 0;
static const void *g_srw_keys[MOCK_MAX_SRW];
static size_t g_srw_used = 0;

static pthread_mutex_t *mock_srw_mutex(PSRWLOCK srw) {
    pthread_mutex_lock(&g_srw_table_mu);
    if (!g_srw_inited) {
        for (size_t i = 0; i < MOCK_MAX_SRW; ++i) {
            assert(pthread_mutex_init(&g_srw_pool[i], NULL) == 0);
        }
        g_srw_inited = 1;
    }
    uintptr_t slot = (uintptr_t)srw->Ptr;
    if (slot > 0 && slot <= g_srw_used && g_srw_keys[slot - 1] == (const void *)srw) {
        pthread_mutex_t *m = &g_srw_pool[slot - 1];
        pthread_mutex_unlock(&g_srw_table_mu);
        return m;
    }
    for (size_t i = 0; i < g_srw_used; ++i) {
        if (g_srw_keys[i] == (const void *)srw) {
            srw->Ptr = (void *)(uintptr_t)(i + 1u);
            pthread_mutex_t *m = &g_srw_pool[i];
            pthread_mutex_unlock(&g_srw_table_mu);
            return m;
        }
    }
    assert(g_srw_used < MOCK_MAX_SRW);
    size_t idx = g_srw_used++;
    g_srw_keys[idx] = (const void *)srw;
    srw->Ptr = (void *)(uintptr_t)(idx + 1u);
    pthread_mutex_t *m = &g_srw_pool[idx];
    pthread_mutex_unlock(&g_srw_table_mu);
    return m;
}

static void InitializeSRWLock(PSRWLOCK srw) {
    srw->Ptr = NULL;
    (void)mock_srw_mutex(srw);
}

static void AcquireSRWLockExclusive(PSRWLOCK srw) {
    pthread_mutex_t *m = mock_srw_mutex(srw);
    assert(pthread_mutex_lock(m) == 0);
}

static void ReleaseSRWLockExclusive(PSRWLOCK srw) {
    pthread_mutex_t *m = mock_srw_mutex(srw);
    assert(pthread_mutex_unlock(m) == 0);
}

static pthread_mutex_t g_mock_mu = PTHREAD_MUTEX_INITIALIZER;
static mock_event_t g_events[512];
static size_t g_event_count = 0;
static int g_record_events = 1;
static int g_rwx_seen = 0;
static int g_fail_alloc = 0;
static int g_fail_protect_at = -1;
static int g_protect_calls = 0;
static int g_fail_flush = 0;
static int g_fail_add_ft = 0;
static int g_fail_del_ft = 0;
static int g_fail_free = 0;
static int g_live_allocs = 0;
static int g_live_fts = 0;

static void record_event_locked(int op, void *addr, size_t len, DWORD param, DWORD64 base64) {
    if (!g_record_events) return;
    assert(g_event_count < (sizeof(g_events) / sizeof(g_events[0])));
    g_events[g_event_count].op = op;
    g_events[g_event_count].addr = addr;
    g_events[g_event_count].len = len;
    g_events[g_event_count].param = param;
    g_events[g_event_count].base64 = base64;
    g_event_count++;
}

static void reset_mock(void) {
    pthread_mutex_lock(&g_mock_mu);
    memset(g_events, 0, sizeof(g_events));
    g_event_count = 0;
    g_record_events = 1;
    g_rwx_seen = 0;
    g_fail_alloc = 0;
    g_fail_protect_at = -1;
    g_protect_calls = 0;
    g_fail_flush = 0;
    g_fail_add_ft = 0;
    g_fail_del_ft = 0;
    g_fail_free = 0;
    pthread_mutex_unlock(&g_mock_mu);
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
    pthread_mutex_lock(&g_mock_mu);
    if (protect == PAGE_EXECUTE_READWRITE) g_rwx_seen = 1;
    assert(protect == PAGE_READWRITE);
    if (g_fail_alloc) {
        pthread_mutex_unlock(&g_mock_mu);
        return NULL;
    }
    void *p = NULL;
    if (posix_memalign(&p, 4096u, size) != 0 || !p) {
        pthread_mutex_unlock(&g_mock_mu);
        return NULL;
    }
    memset(p, 0, size);
    g_live_allocs++;
    record_event_locked(OP_ALLOC, p, size, protect, 0);
    pthread_mutex_unlock(&g_mock_mu);
    return p;
}

static BOOL VirtualProtect(LPVOID addr, SIZE_T size, DWORD new_protect, DWORD *old_protect) {
    pthread_mutex_lock(&g_mock_mu);
    if (new_protect == PAGE_EXECUTE_READWRITE) g_rwx_seen = 1;
    assert(new_protect == PAGE_EXECUTE_READ || new_protect == PAGE_READONLY ||
           new_protect == PAGE_READWRITE);
    if (old_protect) *old_protect = PAGE_READWRITE;
    int idx = g_protect_calls++;
    record_event_locked(OP_PROTECT, addr, size, new_protect, 0);
    BOOL ok = !(g_fail_protect_at >= 0 && idx == g_fail_protect_at);
    pthread_mutex_unlock(&g_mock_mu);
    return ok;
}

static BOOL FlushInstructionCache(HANDLE proc, LPCVOID base, SIZE_T size) {
    assert(proc == (HANDLE)(uintptr_t)0x1234u);
    pthread_mutex_lock(&g_mock_mu);
    record_event_locked(OP_FLUSH, (void *)base, size, 0, 0);
    BOOL ok = !g_fail_flush;
    pthread_mutex_unlock(&g_mock_mu);
    return ok;
}

static BOOL RtlAddFunctionTable(PRUNTIME_FUNCTION funcs, DWORD count, DWORD64 base) {
    pthread_mutex_lock(&g_mock_mu);
    record_event_locked(OP_ADD_FT, (void *)funcs, (size_t)count * sizeof(RUNTIME_FUNCTION), count, base);
    if (g_fail_add_ft) {
        pthread_mutex_unlock(&g_mock_mu);
        return FALSE;
    }
    g_live_fts++;
    pthread_mutex_unlock(&g_mock_mu);
    return TRUE;
}

static BOOL RtlDeleteFunctionTable(PRUNTIME_FUNCTION funcs) {
    pthread_mutex_lock(&g_mock_mu);
    record_event_locked(OP_DEL_FT, (void *)funcs, 0, 0, 0);
    if (g_fail_del_ft) {
        pthread_mutex_unlock(&g_mock_mu);
        return FALSE;
    }
    assert(g_live_fts > 0);
    g_live_fts--;
    pthread_mutex_unlock(&g_mock_mu);
    return TRUE;
}

static BOOL VirtualFree(LPVOID addr, SIZE_T size, DWORD free_type) {
    assert(size == 0);
    assert(free_type == MEM_RELEASE);
    pthread_mutex_lock(&g_mock_mu);
    record_event_locked(OP_FREE, addr, size, free_type, 0);
    if (g_fail_free) {
        pthread_mutex_unlock(&g_mock_mu);
        return FALSE;
    }
    assert(g_live_allocs > 0);
    g_live_allocs--;
    free(addr);
    pthread_mutex_unlock(&g_mock_mu);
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

    bad_relocs[3] = (keel_hp_win_reloc_t){4144u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 0u, -1};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    bad_relocs[3] = (keel_hp_win_reloc_t){4144u, KEEL_HP_WIN_RELOC_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u,
                                          0x80000000ULL + 4148u, 0};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    bad_relocs[3] = (keel_hp_win_reloc_t){8190u, KEEL_HP_WIN_RELOC_IMAGE_REL32,
                                          KEEL_HP_WIN_RELOC_TARGET_IMAGE, 0u, 0u, 0};
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    bad_relocs[1].target = 5000u;
    bad_req.num_relocs = 3u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    bad_relocs[1].target = 0u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    bad_relocs[1].target = 6u;
    bad_relocs[2].target = 4113u;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 2u && g_events[1].op == OP_FREE);

    keel_hp_seg_desc_t rw_segs[2] = {
        {0u, 4096u, KEEL_HP_PROT_RX, 0u},
        {4096u, 4096u, KEEL_HP_PROT_RW, 0u},
    };
    bad_req.segs = rw_segs;
    bad_req.relocs = relocs;
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &bad_req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 0u);

    assert(keel_hp_slot_entry(&ctx, 5u) == prev_entry && ctx.epoch == 1u);
    assert(ctx.mapped_bytes == sizeof(img));
    assert(g_live_allocs == 1 && g_live_fts == 1);
    keel_hp_shutdown(&ctx, NULL);
    assert(g_live_allocs == 0 && g_live_fts == 0);
}

static void test_win64_rollback_and_no_leaked_blocks(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;

    assert(keel_hp_init(&ctx, NULL) == 0);
    /* Slot 10000 lives in a brand-new block (index 2). */
    build_two_page_image(img, segs, &pair, 10000u, relocs, &unwind);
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

    /* Fail VirtualAlloc -> no block published into ctx->blocks. */
    reset_mock();
    g_fail_alloc = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(atomic_load(&ctx.blocks) == NULL);

    /* Fail VirtualProtect -> staged block freed, ctx->blocks remains NULL. */
    reset_mock();
    g_fail_protect_at = 0;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 3u && g_events[2].op == OP_FREE);
    assert(atomic_load(&ctx.blocks) == NULL);
    assert(keel_hp_slot_entry(&ctx, 10000u) == 0u);

    /* Fail FlushInstructionCache -> staged block freed, ctx->blocks remains NULL. */
    reset_mock();
    g_fail_flush = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 5u && g_events[3].op == OP_FLUSH && g_events[4].op == OP_FREE);
    assert(atomic_load(&ctx.blocks) == NULL);

    /* Fail RtlAddFunctionTable -> staged block freed, ctx->blocks remains NULL. */
    reset_mock();
    g_fail_add_ft = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_event_count == 6u && g_events[4].op == OP_ADD_FT && g_events[5].op == OP_FREE);
    assert(atomic_load(&ctx.blocks) == NULL);

    assert(g_rwx_seen == 0 && g_live_allocs == 0 && g_live_fts == 0);
    keel_hp_shutdown(&ctx, NULL);
}

static void test_win64_rollback_free_failure_retained(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;

    assert(keel_hp_init(&ctx, NULL) == 0);
    build_two_page_image(img, segs, &pair, 6u, relocs, &unwind);
    keel_hp_win_commit_t req = {
        .transaction = 777u,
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

    /* Combine VirtualProtect failure + VirtualFree failure during rollback. */
    reset_mock();
    g_fail_protect_at = 0;
    g_fail_free = 1;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_UNSUPPORTED);
    assert(g_live_allocs == 1 && g_live_fts == 0);
    assert(ctx.mapped_bytes == sizeof(img));
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(keel_hp_slot_entry(&ctx, 6u) == 0u);
    assert(atomic_load(&ctx.blocks) == NULL);

    /* Clear VirtualFree fault: next sweep retries and reclaims cleanly. */
    reset_mock();
    assert(keel_hp_poll_once(&ctx, 0) == -1);
    assert(g_event_count == 1u && g_events[0].op == OP_FREE);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(ctx.mapped_bytes == 0u && ctx.reclaimed_slabs_count == 1u);

    keel_hp_shutdown(&ctx, NULL);
}

typedef struct {
    keel_dev_ctx_t *ctx;
    atomic_int stop;
} lookup_race_state_t;

static void *lookup_race_reader(void *arg) {
    lookup_race_state_t *st = (lookup_race_state_t *)arg;
    uint32_t iter = 0;
    while (!atomic_load(&st->stop)) {
        (void)keel_hp_slot_entry(st->ctx, iter % 4u);
        (void)keel_hp_slot_entry(st->ctx, 10000u);
        iter++;
    }
    return NULL;
}

static void test_win64_concurrent_lookup_shutdown_race(void) {
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pairs[2];
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    build_two_page_image(img, segs, &pairs[0], 0u, relocs, &unwind);
    pairs[1] = (keel_hp_pair_t){10000u, 0u, 0u};

    reset_mock();
    pthread_mutex_lock(&g_mock_mu);
    g_record_events = 0;
    pthread_mutex_unlock(&g_mock_mu);

    for (int round = 0; round < 100; ++round) {
        keel_dev_ctx_t ctx;
        keel_hp_direct_slot_t dslot;
        memset(&dslot, 0, sizeof(dslot));
        assert(keel_hp_init(&ctx, NULL) == 0);
        ctx.direct_slot = &dslot;
        ctx.direct_index = 0u;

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
        assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_OK);

        lookup_race_state_t st = {&ctx, 0};
        atomic_init(&st.stop, 0);
        pthread_t th[4];
        for (int i = 0; i < 4; ++i) {
            assert(pthread_create(&th[i], NULL, lookup_race_reader, &st) == 0);
        }
        if ((round & 1) == 0) sched_yield();
        keel_hp_shutdown(&ctx, NULL);
        assert(atomic_load(&dslot.entry) == 0u);
        assert(keel_hp_slot_entry(&ctx, 0u) == 0u);
        assert(keel_hp_slot_entry(&ctx, 10000u) == 0u);
        atomic_store(&st.stop, 1);
        for (int i = 0; i < 4; ++i) {
            assert(pthread_join(th[i], NULL) == 0);
        }
        assert(g_live_allocs == 0 && g_live_fts == 0);
        assert(ctx.mapped_bytes == 0u);
        assert(atomic_load(&ctx.blocks) == NULL);
    }
}

static void test_win64_shutdown_respects_scc_pin(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid = 0;
    void *base = NULL;

    assert(keel_hp_init(&ctx, NULL) == 0);
    build_two_page_image(img, segs, &pair, 4u, relocs, &unwind);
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
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid, NULL, &base) == KEEL_HP_OK);
    uint32_t pin = keel_hp_pin_slot_scc(&ctx, 4u);
    assert(pin == sid);

    /* Shutdown unpublishes slot 4, rejects new commits, and MUST NOT free pinned slab. */
    reset_mock();
    keel_hp_shutdown(&ctx, NULL);
    assert(keel_hp_slot_entry(&ctx, 4u) == 0u);
    assert(g_event_count == 0u);
    assert(g_live_allocs == 1 && g_live_fts == 1);
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(ctx.mapped_bytes == sizeof(img));

    /* New commits must be rejected while shutdown is deferred by the active SCC pin. */
    req.transaction = 9001u;
    assert(keel_hp_win_commit_slab(&ctx, &req, NULL, NULL, NULL) == KEEL_HP_INVALID);
    assert(g_event_count == 0u && g_live_allocs == 1 && g_live_fts == 1);

    /* Once the SCC pin is released, slab is unregistered and freed immediately. */
    reset_mock();
    assert(keel_hp_release_slab_scc(&ctx, pin) == 1);
    assert(g_event_count == 2u);
    assert(g_events[0].op == OP_DEL_FT && g_events[0].addr == (uint8_t *)base + 4096u);
    assert(g_events[1].op == OP_FREE && g_events[1].addr == base);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(ctx.mapped_bytes == 0u && ctx.reclaimed_slabs_count == 1u);

    /* Final quiescent shutdown frees remaining slot blocks cleanly. */
    keel_hp_shutdown(&ctx, NULL);
    assert(atomic_load(&ctx.blocks) == NULL);
}

static void test_win64_destroy_failures_and_auto_sweep(void) {
    keel_dev_ctx_t ctx;
    keel_hp_direct_slot_t dslot;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pair;
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid1 = 0, sid2 = 0, sid3 = 0;
    void *base1 = NULL, *base2 = NULL, *base3 = NULL;

    memset(&dslot, 0, sizeof(dslot));
    assert(keel_hp_init(&ctx, NULL) == 0);
    ctx.direct_slot = &dslot;
    ctx.direct_index = 1u;

    build_two_page_image(img, segs, &pair, 1u, relocs, &unwind);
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

    /* 1. RtlDeleteFunctionTable failure preserves state/accounting and never frees. */
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid1, NULL, &base1) == KEEL_HP_OK);
    reset_mock();
    g_fail_del_ft = 1;
    assert(keel_hp_win_retire_slab(&ctx, sid1) == -1);
    assert(g_event_count == 1u && g_events[0].op == OP_DEL_FT);
    assert(g_live_fts == 1 && g_live_allocs == 1);
    assert(ctx.mapped_bytes == sizeof(img) && ctx.reclaimed_slabs_count == 0u);

    /* Retry succeeds via automatic sweep inside keel_hp_poll_once. */
    reset_mock();
    assert(keel_hp_poll_once(&ctx, 0) == -1);
    assert(g_event_count == 2u && g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);
    assert(g_live_fts == 0 && g_live_allocs == 0);
    assert(ctx.mapped_bytes == 0u && ctx.reclaimed_slabs_count == 1u);

    /* 2. VirtualFree failure preserves slab/accounting and retry skips second DEL_FT. */
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid2, NULL, &base2) == KEEL_HP_OK);
    reset_mock();
    g_fail_free = 1;
    assert(keel_hp_win_retire_slab(&ctx, sid2) == -1);
    assert(g_event_count == 2u && g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);
    assert(g_live_fts == 0 && g_live_allocs == 1);
    assert(ctx.mapped_bytes == sizeof(img) && ctx.reclaimed_slabs_count == 1u);

    /* Retry via automatic sweep inside subsequent commit. */
    reset_mock();
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid3, NULL, &base3) == KEEL_HP_OK);
    assert(g_events[0].op == OP_FREE && g_events[0].addr == base2);
    assert(g_live_fts == 1 && g_live_allocs == 1);
    assert(ctx.mapped_bytes == sizeof(img) && ctx.reclaimed_slabs_count == 2u);

    /* 3. Deferred direct-reader retirement auto-sweeps on keel_hp_poll_once after drain. */
    atomic_store(&dslot.readers, 1u);
    reset_mock();
    assert(keel_hp_win_retire_slab(&ctx, sid3) == 0);
    assert(atomic_load(&dslot.entry) == 0u);
    assert(g_event_count == 0u && g_live_allocs == 1 && g_live_fts == 1);

    atomic_store(&dslot.readers, 0u);
    reset_mock();
    assert(keel_hp_poll_once(&ctx, 0) == -1);
    assert(g_event_count == 2u && g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(ctx.mapped_bytes == 0u && ctx.reclaimed_slabs_count == 3u);

    keel_hp_shutdown(&ctx, NULL);
}

static void test_win64_multislot_batch_refcount(void) {
    keel_dev_ctx_t ctx;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pairs[2];
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    uint32_t sid1 = 0, sid2 = 0, sid3 = 0;

    assert(keel_hp_init(&ctx, NULL) == 0);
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
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid1, NULL, NULL) == KEEL_HP_OK);
    req.num_pairs = 1u;
    req.pairs = &pairs[0];
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid2, NULL, NULL) == KEEL_HP_OK);
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(g_live_allocs == 2 && g_live_fts == 2);

    /* Slot 2 is still live on slab 1, so pinning slot 2 must succeed! */
    uint32_t pin2 = keel_hp_pin_slot_scc(&ctx, 2u);
    assert(pin2 == sid1);
    req.pairs = &pairs[1];
    assert(keel_hp_win_commit_slab(&ctx, &req, &sid3, NULL, NULL) == KEEL_HP_OK);
    assert(ctx.reclaimed_slabs_count == 0u);
    assert(g_live_allocs == 3 && g_live_fts == 3);

    reset_mock();
    assert(keel_hp_release_slab_scc(&ctx, pin2) == 1);
    assert(g_event_count == 2u && g_events[0].op == OP_DEL_FT && g_events[1].op == OP_FREE);
    assert(g_live_allocs == 2 && g_live_fts == 2);

    keel_hp_shutdown(&ctx, NULL);
    assert(g_live_allocs == 0 && g_live_fts == 0);
}

typedef struct {
    keel_dev_ctx_t *ctx;
    atomic_int stop;
    atomic_uint_fast32_t last_sid;
} stress_state_t;

static void *stress_writer(void *arg) {
    stress_state_t *st = (stress_state_t *)arg;
    uint8_t img[8192];
    keel_hp_seg_desc_t segs[2];
    keel_hp_pair_t pairs[2];
    keel_hp_win_reloc_t relocs[3];
    keel_hp_win_unwind_t unwind;
    build_two_page_image(img, segs, &pairs[0], 0u, relocs, &unwind);

    for (uint32_t i = 0; i < 40u; ++i) {
        uint32_t slot_a = i % 4u;
        pairs[0] = (keel_hp_pair_t){slot_a, 0u, 0u};
        pairs[1] = (keel_hp_pair_t){(slot_a + 1u) % 4u, 0u, 0u};
        keel_hp_win_commit_t req = {
            .transaction = 1000u + i,
            .image = img,
            .total_bytes = sizeof(img),
            .segs = segs,
            .num_segs = 2u,
            .num_pairs = (i % 3u == 0u) ? 2u : 1u,
            .pairs = pairs,
            .relocs = relocs,
            .num_relocs = 3u,
            .unwind = unwind,
        };
        uint32_t sid = 0;
        int rc = keel_hp_win_commit_slab(st->ctx, &req, &sid, NULL, NULL);
        assert(rc == KEEL_HP_OK && sid != 0u);
        atomic_store(&st->last_sid, sid);
        if ((i & 3u) == 0u) sched_yield();
    }
    atomic_store(&st->stop, 1);
    return NULL;
}

static void *stress_pinner(void *arg) {
    stress_state_t *st = (stress_state_t *)arg;
    uint32_t iter = 0;
    while (!atomic_load(&st->stop)) {
        uint32_t pin = keel_hp_pin_slot_scc(st->ctx, iter % 4u);
        if (pin != 0u) {
            (void)keel_hp_slot_entry(st->ctx, iter % 4u);
            sched_yield();
            int rc = keel_hp_release_slab_scc(st->ctx, pin);
            assert(rc == 0 || rc == 1);
        }
        iter++;
    }
    return NULL;
}

static void *stress_reader(void *arg) {
    stress_state_t *st = (stress_state_t *)arg;
    uint32_t iter = 0;
    while (!atomic_load(&st->stop)) {
        (void)keel_hp_slot_entry(st->ctx, iter % 4u);
        assert(keel_hp_slot_entry(st->ctx, 5000u) == 0u);
        iter++;
    }
    return NULL;
}

static void *stress_sweeper(void *arg) {
    stress_state_t *st = (stress_state_t *)arg;
    uint32_t iter = 0;
    while (!atomic_load(&st->stop)) {
        (void)keel_hp_poll_once(st->ctx, 0);
        if ((iter % 7u) == 0u) {
            uint32_t sid = atomic_load(&st->last_sid);
            if (sid != 0u) {
                int rc = keel_hp_win_retire_slab(st->ctx, sid);
                assert(rc == -1 || rc == 0 || rc == 1);
            }
        }
        sched_yield();
        iter++;
    }
    return NULL;
}

static void test_win64_concurrent_stress(void) {
    keel_dev_ctx_t ctx;
    stress_state_t st;
    pthread_t th[4];

    reset_mock();
    pthread_mutex_lock(&g_mock_mu);
    g_record_events = 0;
    pthread_mutex_unlock(&g_mock_mu);

    assert(keel_hp_init(&ctx, NULL) == 0);
    st.ctx = &ctx;
    atomic_init(&st.stop, 0);
    atomic_init(&st.last_sid, 0);

    assert(pthread_create(&th[0], NULL, stress_writer, &st) == 0);
    assert(pthread_create(&th[1], NULL, stress_pinner, &st) == 0);
    assert(pthread_create(&th[2], NULL, stress_reader, &st) == 0);
    assert(pthread_create(&th[3], NULL, stress_sweeper, &st) == 0);
    for (int i = 0; i < 4; ++i) {
        assert(pthread_join(th[i], NULL) == 0);
    }

    keel_hp_shutdown(&ctx, NULL);
    assert(g_rwx_seen == 0);
    assert(g_live_allocs == 0 && g_live_fts == 0);
    assert(ctx.mapped_bytes == 0u);
    assert(atomic_load(&ctx.blocks) == NULL);
}

int main(void) {
    test_win64_init_and_exports();
    test_win64_wx_ordering_and_seh_lifecycle();
    test_win64_zero_unwind_entries();
    test_win64_reloc_and_unwind_fail_closed();
    test_win64_rollback_and_no_leaked_blocks();
    test_win64_rollback_free_failure_retained();
    test_win64_shutdown_respects_scc_pin();
    test_win64_destroy_failures_and_auto_sweep();
    test_win64_multislot_batch_refcount();
    test_win64_concurrent_stress();
    test_win64_concurrent_lookup_shutdown_race();
    printf("PASS test_rt_hotpatch_win64 (W^X, SEH, SRWLOCK, lookup-gate shutdown, auto-sweep, stress)\n");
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
