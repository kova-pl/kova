#ifdef NDEBUG
#undef NDEBUG
#endif
#include "kova/runtime/rt_hotpatch.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <time.h>
#include <pthread.h>

/* KHP2 rev-3 runtime exports implemented in runtime/native/rt_hotpatch.c */
#define KOVA_KHP2_REVISION 3u
#define KOVA_KHP2_OP_HELLO 7u
#define KOVA_KHP2_OP_COMMIT_BATCH 9u
#define KOVA_KHP2_OP_BEGIN 10u
#define KOVA_KHP2_OP_PUT_GRAPH 11u
#define KOVA_KHP2_OP_PREPARE 12u
#define KOVA_KHP2_OP_STATUS 13u
#define KOVA_KHP2_OP_ABORT 14u
#define KOVA_KHP2_OP_ACK 15u
#define KOVA_KHP2_MAX_HAZARD_SLOTS 64u
#define KOVA_KHP2_MAX_GENERATIONS 64u
#define KOVA_KHP2_MAX_PIN_TOKEN 0x01FFFFFFFFFFFFFFULL

enum {
    KOVA_KHP2_OK = 0u,
    KOVA_KHP2_ERR = 1u,
    KOVA_KHP2_UNAUTH = 2u,
    KOVA_KHP2_BUDGET_EXCEEDED = 3u,
    KOVA_KHP2_SLOT_BUSY = 4u,
    KOVA_KHP2_HAZARD_SLOTS_FULL = 5u,
    KOVA_KHP2_GEN_TABLE_FULL = 6u,
    KOVA_KHP2_ACQUIRE_CONTENTION = 7u,
    KOVA_KHP2_INVALID_PIN = 8u,
    KOVA_KHP2_TOKEN_EXHAUSTED = 9u
};

typedef struct {
    uint32_t status, payload_len;
    uint64_t active_epoch;
} khp2_r3_reply_t;
typedef struct {
    uint32_t slot_id, flags;
    uint8_t graph_digest[32];
    uint8_t entry_symbol[32];
    uint8_t abi_digest[32];
} khp2_r3_slot_upd_t;
typedef struct {
    uint64_t tx_id, expected_epoch;
} khp2_r3_begin_t;
typedef struct {
    uint64_t tx_id;
    uint32_t update_count, flags;
} khp2_r3_put_hdr_t;
typedef struct {
    uint64_t tx_id;
    uint8_t batch_digest[32];
} khp2_r3_tx_digest_t;
typedef struct {
    uint64_t tx_id, expected_epoch;
    uint8_t next_plan[32];
    uint8_t batch_digest[32];
} khp2_r3_commit_t;
typedef struct {
    uint32_t state, flags;
    uint64_t epoch, count_or_tx;
} khp2_r3_status_t;
typedef struct {
    uint32_t hazard_slot, gen_idx;
    uint64_t epoch, token;
} khp2_r3_pin_t;
typedef struct kova_dispatch_root kova_dispatch_root_t;

typedef void *(*khp2_r3_resolve_fn)(const khp2_r3_slot_upd_t *upd, void *user_ctx);
extern int kova_khp2_ctx_init_rev3(keel_dev_ctx_t *ctx, uint32_t slot_count);
extern kova_dispatch_root_t *kova_khp2_ctx_get_root(keel_dev_ctx_t *ctx);
extern void kova_khp2_ctx_release_root(kova_dispatch_root_t *root);
extern int kova_khp2_ctx_ack_tx(keel_dev_ctx_t *ctx, uint64_t tx_id, const uint8_t digest[32]);
extern int kova_khp2_ctx_set_resolver(keel_dev_ctx_t *ctx, khp2_r3_resolve_fn fn, void *user_ctx);
extern int kova_khp2_ctx_register_target(keel_dev_ctx_t *ctx, uint32_t slot_id,
                                         const uint8_t graph_digest[32],
                                         const uint8_t entry_symbol[32],
                                         const uint8_t abi_digest[32],
                                         void *fn_ptr);
extern int kova_khp2_ctx_call_i32(keel_dev_ctx_t *ctx, uint32_t slot_id, int32_t *out_val);
extern int kova_khp2_root_advance_token(kova_dispatch_root_t *root, uint64_t new_next_token);
extern int kova_khp2_root_begin_close_and_drain(kova_dispatch_root_t *root, uint32_t timeout_ms);
extern int kova_khp2_root_acquire_pin(kova_dispatch_root_t *root, khp2_r3_pin_t *out_pin);
extern int kova_khp2_root_acquire_pin_in_slot(kova_dispatch_root_t *root, uint32_t slot, khp2_r3_pin_t *out_pin);
extern int kova_khp2_root_release_pin(kova_dispatch_root_t *root, const khp2_r3_pin_t *pin);
extern int kova_khp2_root_read_slot(const kova_dispatch_root_t *root, const khp2_r3_pin_t *pin,
                                    uint32_t slot_idx, void **out_ptr);
extern int kova_khp2_root_publish_next(kova_dispatch_root_t *root, uint64_t new_epoch,
                                       void **owned_slot_table, uint32_t slot_count);
extern uint64_t kova_khp2_root_active_idx(const kova_dispatch_root_t *root);
extern uint64_t kova_khp2_root_active_epoch(const kova_dispatch_root_t *root);
extern uint64_t kova_khp2_root_reclaimed_count(const kova_dispatch_root_t *root);
extern bool kova_khp2_root_is_gen_protected(const kova_dispatch_root_t *root, uint32_t gen_idx);
extern void kova_khp2_root_drain_reclaimable(kova_dispatch_root_t *root);
typedef void (*khp2_r3_reclaim_fn)(void **slot_table, uint32_t slot_count, void *user_ctx);
extern int kova_khp2_root_init(kova_dispatch_root_t *root, uint32_t slot_count, void *const *initial_slots,
                               khp2_r3_reclaim_fn reclaim_fn, void *reclaim_ctx);
extern void kova_khp2_root_destroy(kova_dispatch_root_t *root);
/* Mirror layout only for token exhaustion test via offset check isn't needed;
 * expose a clean helper symbol test directly on real server root and isolated root. */
extern void *malloc(size_t);

static keel_dev_ctx_t ctx;
static char path[96];
static uint8_t cookie[16] = {1};
static int fd;
static size_t page;
static _Atomic(uintptr_t) cells[4097];
static keel_hp_symbol_t symbols[4097];
static char pool[65536] = "app";
static int patches, assets, statuses;
static atomic_bool slow;

static int dial(void) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    strcpy(addr.sun_path, path);
    int client = socket(AF_UNIX, SOCK_STREAM, 0);
    int capacity = 128 * 1024;
    assert(!setsockopt(client, SOL_SOCKET, SO_SNDBUF, &capacity, sizeof capacity));
    assert(client >= 0 && connect(client, (void *)&addr, sizeof addr) == 0);
    return client;
}
static void send_frame(uint16_t op, const void *body, size_t n) {
    keel_hp_msg_hdr_t h = {KEEL_HP_MAGIC_V2, op, 0, n};
    assert(write(fd, &h, sizeof h) == sizeof h);
    for (size_t i = 0; i < n;) {
        ssize_t m = write(fd, (const char *)body + i, n - i);
        assert(m > 0);
        i += m;
    }
}
static keel_hp_reply_t receive(void *out, size_t capacity) {
    keel_hp_reply_t r;
    assert(recv(fd, &r, sizeof r, MSG_WAITALL) == sizeof r);
    assert(r.payload_len <= capacity);
    if (r.payload_len) assert(recv(fd, out, r.payload_len, MSG_WAITALL) == r.payload_len);
    return r;
}
static keel_hp_reply_t rpc(uint16_t op, const void *body, size_t n, void *out, size_t capacity) {
    send_frame(op, body, n);
    assert(keel_hp_poll_once(&ctx, 1000) != 0);
    return receive(out, capacity);
}
static void connect_verified(void) {
    fd = dial();
    keel_hp_poll_once(&ctx, 1000);
    keel_hp_hello_t hello;
    keel_hp_reply_t r = rpc(KEEL_HP_OP_HELLO, cookie, 16, &hello, sizeof hello);
    assert(!r.status && r.payload_len == sizeof hello && hello.page_size == page);
    assert(hello.wx_mode == KEEL_HP_ANON_WX && hello.text_hint_addr);
}
static void event(void *closure, void *e) {
    switch (*(int *)closure) {
    case KEEL_HP_OP_COMMIT_BATCH:
        patches++;
        assert(kova_hp_event_epoch(e) == (uint64_t)patches);
        if (patches == 1) {
            assert(kova_hp_event_count(e) == 128);
            assert(strlen(kova_hp_event_text(e, 0, false)) > 120);
            assert(!strcmp(kova_hp_event_text(e, 0, true), "app"));
        }
        break;
    case KEEL_HP_OP_RELOAD_STATUS:
        assert(!strcmp(kova_hp_event_text(e, 0, false), "compile error"));
        statuses++;
        break;
    case KEEL_HP_OP_ASSET_CHANGED:
        assert(!strcmp(kova_hp_event_text(e, 0, false), "a.css"));
        assets++;
        break;
    case KEEL_HP_OP_PREPARE_RESTART:
        if (slow) usleep(350000);
        assert(kova_hp_state_put(e, "key", 3, "x\0y", 3));
        break;
    }
}
static void subscribe(int op) {
    int *id = kova_hp_callback_alloc(sizeof(int));
    assert(id);
    *id = op;
    kova_hp_subscribe(op, event, id);
}
static void framework(void) {
    char data[128];
    kova_hp_watch("*.css", 5);
    assert(rpc(KEEL_HP_OP_WATCH_ASSETS, NULL, 0, data, sizeof data).payload_len == 6 &&
           !strcmp(data, "*.css"));
    assert(!rpc(KEEL_HP_OP_ASSET_CHANGED, "a.css", 6, NULL, 0).status && assets == 1);
    assert(!rpc(KEEL_HP_OP_RELOAD_STATUS, "compile error", 14, NULL, 0).status && statuses == 1);
    keel_hp_reply_t r = rpc(KEEL_HP_OP_PREPARE_RESTART, NULL, 0, data, sizeof data);
    assert(!r.status && r.payload_len == 14);
    assert(!rpc(KEEL_HP_OP_RESTORE_STATE, data, r.payload_len, NULL, 0).status);
    assert(kova_hp_state_take("key", 3, NULL, 0) == 3);
    assert(kova_hp_state_take("key", 3, data, sizeof data) == 3 && !memcmp(data, "x\0y", 3));
    assert(kova_hp_state_take("key", 3, data, sizeof data) == -1);
    slow = true;
    assert(rpc(KEEL_HP_OP_PREPARE_RESTART, NULL, 0, NULL, 0).status == KEEL_HP_TIMEOUT);
}
static keel_hp_reply_t reserve(size_t bytes, keel_hp_reservation_t *out) {
    keel_hp_reserve_t request = {bytes, 0};
    return rpc(KEEL_HP_OP_RESERVE_SLAB, &request, sizeof request, out, sizeof *out);
}
static void publish(unsigned tx, bool invalid) {
    keel_hp_reservation_t slot;
    unsigned segments = tx == 1 ? 2 : 1;
    size_t bytes = segments * page;
    assert(!reserve(bytes, &slot).status && slot.base % page == 0);
    unsigned count = tx == 1 ? 128 : 1;
    size_t n = sizeof(keel_hp_batch_t) + segments * sizeof(keel_hp_seg_desc_t) +
               count * sizeof(keel_hp_pair_t) + bytes;
    keel_hp_batch_t *b = calloc(1, n);
    assert(b);
    *b = (keel_hp_batch_t){tx, slot.slab_id, segments, count, 0};
    keel_hp_seg_desc_t *seg = (void *)(b + 1);
    *seg = (keel_hp_seg_desc_t){0, page, KEEL_HP_PROT_RX, 0};
    if (segments == 2) seg[1] = (keel_hp_seg_desc_t){page, page, KEEL_HP_PROT_RO, 0};
    keel_hp_pair_t *pairs = (void *)(seg + segments);
    for (unsigned i = 0; i < count; i++)
        pairs[i] = (keel_hp_pair_t){4096 - i, 0, slot.base};
#ifdef __aarch64__
    const uint32_t code[] = {0x52800540, 0xd65f03c0}; /* mov w0,#42; ret */
#elif defined(__x86_64__)
    const uint8_t code[] = {0xb8, 42, 0, 0, 0, 0xc3};
#else
    const uint8_t code[] = {0};
#endif
    memcpy(pairs + count, code, sizeof code);
    if (invalid) pairs[count - 1].entry += page;
    keel_hp_reply_t r = rpc(KEEL_HP_OP_COMMIT_BATCH, b, n, NULL, 0);
    if (invalid) {
        assert(r.status == KEEL_HP_INVALID && !ctx.epoch && !cells[4096]);
    } else {
        assert(!r.status && r.epoch == tx && (unsigned)patches == tx);
        for (unsigned i = 0; i < count; i++)
            assert(cells[4096 - i] == slot.base);
        if (tx == 1) {
            close(fd);
            keel_hp_poll_once(&ctx, 1000);
            connect_verified();
            r = rpc(KEEL_HP_OP_COMMIT_BATCH, b, n, NULL, 0);
            assert(!r.status && r.epoch == 1 && patches == 1);
            pairs[0].entry += 4;
            assert(rpc(KEEL_HP_OP_COMMIT_BATCH, b, n, NULL, 0).status == KEEL_HP_INVALID);
            pairs[0].entry -= 4;
            ((unsigned char *)b)[n - 1] ^= 1;
            assert(rpc(KEEL_HP_OP_COMMIT_BATCH, b, n, NULL, 0).status == KEEL_HP_INVALID);
            assert(ctx.epoch == 1 && patches == 1 && cells[4096] == slot.base);
        }
    }
    free(b);
}
static void bootstrap(void) {
    int pipefd[2];
    assert(!pipe(pipefd));
    char number[32];
    snprintf(number, sizeof number, "%d", pipefd[1]);
    setenv("KOVA_HOTPATCH_SOCK", path, 1);
    setenv("KOVA_HOTPATCH_COOKIE", "01000000000000000000000000000000", 1);
    setenv("KOVA_HOTPATCH_READY_FD", number, 1);
    kova_hp_auto_bootstrap();
    char ready;
    assert(read(pipefd[0], &ready, 1) == 1 && ready == '1');
    close(pipefd[0]);
    assert(!getenv("KOVA_HOTPATCH_SOCK") && !getenv("KOVA_HOTPATCH_COOKIE") &&
           !getenv("KOVA_HOTPATCH_READY_FD"));
    fd = dial();
    send_frame(KEEL_HP_OP_HELLO, cookie, 16);
    keel_hp_hello_t hello;
    assert(!receive(&hello, sizeof hello).status);
    close(fd);
}
static void cleanup(void) {
    assert(access(path, F_OK) != 0);
    strcat(path, ".lock");
    unlink(path);
}

static void send_r3(uint16_t op, uint16_t rev, const void *body, size_t n) {
    keel_hp_msg_hdr_t h = {KEEL_HP_MAGIC_V2, op, rev, (uint32_t)n};
    assert(write(fd, &h, sizeof h) == (ssize_t)sizeof h);
    for (size_t i = 0; i < n;) {
        ssize_t m = write(fd, (const char *)body + i, n - i);
        assert(m > 0);
        i += (size_t)m;
    }
}
static khp2_r3_reply_t recv_r3(void *out, size_t capacity) {
    khp2_r3_reply_t r;
    assert(recv(fd, &r, sizeof r, MSG_WAITALL) == (ssize_t)sizeof r);
    assert(r.payload_len <= capacity);
    if (r.payload_len) assert(recv(fd, out, r.payload_len, MSG_WAITALL) == (ssize_t)r.payload_len);
    return r;
}
static keel_dev_ctx_t *r3_ctx_ptr;

static khp2_r3_reply_t rpc_r3(uint16_t op, const void *body, size_t n, void *out, size_t capacity) {
    send_r3(op, KOVA_KHP2_REVISION, body, n);
    assert(keel_hp_poll_once(r3_ctx_ptr, 1000) != 0);
    return recv_r3(out, capacity);
}

struct r3_reader_arg {
    kova_dispatch_root_t *root;
    _Atomic(bool) stop;
    _Atomic(uint64_t) checks;
    _Atomic(uint64_t) torn_reads;
};

static void *r3_reader_thread(void *vp) {
    struct r3_reader_arg *a = vp;
    while (!atomic_load_explicit(&a->stop, memory_order_acquire)) {
        khp2_r3_pin_t pin;
        int rc = kova_khp2_root_acquire_pin(a->root, &pin);
        if (rc != (int)KOVA_KHP2_OK) {
            sched_yield();
            continue;
        }
        void *first = NULL;
        assert(kova_khp2_root_read_slot(a->root, &pin, 0, &first) == (int)KOVA_KHP2_OK);
        for (uint32_t s = 1; s < 16; ++s) {
            void *cur = NULL;
            assert(kova_khp2_root_read_slot(a->root, &pin, s, &cur) == (int)KOVA_KHP2_OK);
            if (cur != first) {
                atomic_fetch_add_explicit(&a->torn_reads, 1u, memory_order_relaxed);
            }
        }
        assert(kova_khp2_root_release_pin(a->root, &pin) == (int)KOVA_KHP2_OK);
        atomic_fetch_add_explicit(&a->checks, 1u, memory_order_relaxed);
    }
    return NULL;
}

static void fill_batch_upds(uint8_t *buf, uint64_t tx_id, uint64_t gen_seed) {
    khp2_r3_put_hdr_t ph = {tx_id, 16u, 0u};
    memcpy(buf, &ph, sizeof ph);
    khp2_r3_slot_upd_t *u = (khp2_r3_slot_upd_t *)(buf + sizeof ph);
    for (uint32_t i = 0; i < 16u; ++i) {
        memset(&u[i], 0, sizeof u[i]);
        u[i].slot_id = i;
        memcpy(u[i].graph_digest, &gen_seed, 8u);
        memcpy(u[i].entry_symbol, &gen_seed, 8u);
        memcpy(u[i].abi_digest, &gen_seed, 8u);
    }
}

static int32_t r3_fn_gen_a(void) { return 111; }
static int32_t r3_fn_gen_b(void) { return 222; }

static void *r3_test_resolver(const khp2_r3_slot_upd_t *u, void *user_ctx) {
    (void)user_ctx;
    uint64_t seed = 0u;
    memcpy(&seed, u->graph_digest, 8u);
    if (seed == 0xDEADu) return NULL; /* Force unresolved target rejection test */
    return (seed & 1u) ? (void *)&r3_fn_gen_a : (void *)&r3_fn_gen_b;
}

struct r3_drain_arg {
    kova_dispatch_root_t *root;
    khp2_r3_pin_t pin;
    _Atomic(bool) holding;
    _Atomic(bool) released;
    _Atomic(int32_t) observed_val;
};

static void *r3_drain_holder(void *vp) {
    struct r3_drain_arg *a = vp;
    atomic_store_explicit(&a->holding, true, memory_order_release);
    usleep(30000);
    void *entry = NULL;
    assert(kova_khp2_root_read_slot(a->root, &a->pin, 0u, &entry) == (int)KOVA_KHP2_OK);
    assert(entry != NULL);
    int32_t (*fn)(void) = (int32_t (*)(void))(uintptr_t)entry;
    atomic_store_explicit(&a->observed_val, fn(), memory_order_relaxed);
    atomic_store_explicit(&a->released, true, memory_order_release);
    assert(kova_khp2_root_release_pin(a->root, &a->pin) == (int)KOVA_KHP2_OK);
    kova_khp2_ctx_release_root(a->root);
    return NULL;
}

static void test_rev3_and_hazard_dispatch(void) {
    char r3_path[96];
    snprintf(r3_path, sizeof r3_path, "/tmp/kova-hp3-%d.sock", getpid());
    keel_dev_ctx_t r3_ctx;
    assert(!keel_hp_init_v2(&r3_ctx, r3_path, cookie, NULL));
    assert(kova_khp2_ctx_init_rev3(&r3_ctx, 16u) == (int)KOVA_KHP2_OK);
    assert(kova_khp2_ctx_set_resolver(&r3_ctx, r3_test_resolver, NULL) == (int)KOVA_KHP2_OK);
    kova_dispatch_root_t *root = kova_khp2_ctx_get_root(&r3_ctx);
    assert(root != NULL);
    r3_ctx_ptr = &r3_ctx;

    /* Temporarily redirect global path so dial() connects to r3_path */
    char saved_path[96];
    memcpy(saved_path, path, sizeof path);
    memcpy(path, r3_path, sizeof path);

    /* 1. Invalid revision (e.g. 2) must be rejected fail-closed (no rev-2/rev-3 mixing) */
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    send_r3(KOVA_KHP2_OP_HELLO, 2u, cookie, 16u);
    assert(keel_hp_poll_once(r3_ctx_ptr, 1000) == -1);
    assert(r3_ctx_ptr->client_fd == -1);
    close(fd);

    /* Incompatible rev-2 (reserved=0) on a rev-3 ctx must also be rejected */
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    send_r3(KOVA_KHP2_OP_HELLO, 0u, cookie, 16u);
    assert(keel_hp_poll_once(r3_ctx_ptr, 1000) == -1);
    assert(r3_ctx_ptr->client_fd == -1);
    close(fd);

    /* 2. Unauthenticated non-HELLO rev-3 frame must return UNAUTH and drop */
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    khp2_r3_reply_t ur = rpc_r3(KOVA_KHP2_OP_STATUS, NULL, 0u, NULL, 0u);
    assert(ur.status == KOVA_KHP2_UNAUTH);
    assert(r3_ctx_ptr->client_fd == -1);
    close(fd);

    /* 3. Authenticated HELLO rev-3 */
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    keel_hp_hello_t hello;
    khp2_r3_reply_t hr = rpc_r3(KOVA_KHP2_OP_HELLO, cookie, 16u, &hello, sizeof hello);
    assert(hr.status == KOVA_KHP2_OK && hr.payload_len == sizeof hello && hr.active_epoch == 0u);
    assert(hello.page_size == page && hello.wx_mode == KEEL_HP_ANON_WX);

    /* 4. Exclusive hazard-slot ownership, SLOT_BUSY, stale ABA pin rejection */
    khp2_r3_pin_t pin0, pin0_dup;
    assert(kova_khp2_root_acquire_pin_in_slot(root, 0u, &pin0) == (int)KOVA_KHP2_OK);
    assert(kova_khp2_root_acquire_pin_in_slot(root, 0u, &pin0_dup) == (int)KOVA_KHP2_SLOT_BUSY);
    uint64_t rec_before = kova_khp2_root_reclaimed_count(root);

    /* 5. Commit tx=1 over real UDS while gen 0 is hazard-pinned -> gen 0 MUST NOT reclaim! */
    uint8_t digest1[32] = {0x11};
    khp2_r3_begin_t beg1 = {1u, 0u};
    assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &beg1, sizeof beg1, NULL, 0u).status == KOVA_KHP2_OK);
    uint8_t put_buf[sizeof(khp2_r3_put_hdr_t) + 16u * sizeof(khp2_r3_slot_upd_t)];
    fill_batch_upds(put_buf, 1u, 0xA001u); /* odd -> r3_fn_gen_a (111) */
    assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
    khp2_r3_tx_digest_t prep1 = {1u};
    memcpy(prep1.batch_digest, digest1, 32u);
    assert(rpc_r3(KOVA_KHP2_OP_PREPARE, &prep1, sizeof prep1, NULL, 0u).status == KOVA_KHP2_OK);
    khp2_r3_commit_t com1 = {1u, 0u};
    memcpy(com1.batch_digest, digest1, 32u);
    khp2_r3_reply_t cr1 = rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &com1, sizeof com1, NULL, 0u);
    assert(cr1.status == KOVA_KHP2_OK && cr1.active_epoch == 1u);
    /* P0 #2: Legacy ctx->epoch MUST remain 0 (completely isolated from rev3_epoch!) */
    assert(atomic_load(&r3_ctx_ptr->epoch) == 0u);
    /* P0 #1: Real executable dispatch returns 111 AND keel_hp_slot_entry matches! */
    int32_t call_out = 0;
    assert(kova_khp2_ctx_call_i32(r3_ctx_ptr, 0u, &call_out) == (int)KOVA_KHP2_OK && call_out == 111);
    assert(keel_hp_slot_entry(r3_ctx_ptr, 0u) == (uintptr_t)&r3_fn_gen_a);
    assert(kova_khp2_root_is_gen_protected(root, pin0.gen_idx));
    assert(kova_khp2_root_reclaimed_count(root) == rec_before);

    /* Idempotent replay returns epoch 1; conflicting digest returns ERR */
    assert(rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &com1, sizeof com1, NULL, 0u).active_epoch == 1u);
    khp2_r3_commit_t bad_com1 = com1;
    bad_com1.batch_digest[0] ^= 0xFF;
    assert(rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &bad_com1, sizeof bad_com1, NULL, 0u).status == KOVA_KHP2_ERR);

    /* STATUS recovery reports COMMITTED (5) and epoch 1; wire OP_ACK marks acknowledged */
    khp2_r3_status_t srep;
    khp2_r3_reply_t sr = rpc_r3(KOVA_KHP2_OP_STATUS, &prep1, sizeof prep1, &srep, sizeof srep);
    assert(sr.status == KOVA_KHP2_OK && sr.payload_len == sizeof srep);
    assert(srep.state == 5u && srep.epoch == 1u && srep.flags == 0u);
    khp2_r3_tx_digest_t bad_ack = prep1;
    bad_ack.batch_digest[0] ^= 1u;
    assert(rpc_r3(KOVA_KHP2_OP_ACK, &bad_ack, sizeof bad_ack, NULL, 0u).status == KOVA_KHP2_ERR);
    assert(rpc_r3(KOVA_KHP2_OP_ACK, &prep1, sizeof prep1, NULL, 0u).status == KOVA_KHP2_OK);
    sr = rpc_r3(KOVA_KHP2_OP_STATUS, &prep1, sizeof prep1, &srep, sizeof srep);
    assert(sr.status == KOVA_KHP2_OK && srep.flags == 1u);

    /* Releasing pin0 triggers deferred reclamation of gen 0! */
    assert(kova_khp2_root_release_pin(root, &pin0) == (int)KOVA_KHP2_OK);
    assert(kova_khp2_root_reclaimed_count(root) == rec_before + 1u);
    /* Re-acquire slot 0, then verify stale pin0 CANNOT clear the new owner (ABA guard)! */
    khp2_r3_pin_t pin0_new;
    assert(kova_khp2_root_acquire_pin_in_slot(root, 0u, &pin0_new) == (int)KOVA_KHP2_OK);
    assert(kova_khp2_root_release_pin(root, &pin0) == (int)KOVA_KHP2_INVALID_PIN);
    assert(kova_khp2_root_release_pin(root, &pin0_new) == (int)KOVA_KHP2_OK);

    /* Unresolved target (seed=0xDEAD) MUST fail closed without changing epoch */
    khp2_r3_begin_t beg_dead = {9999u, 1u};
    assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &beg_dead, sizeof beg_dead, NULL, 0u).status == KOVA_KHP2_OK);
    fill_batch_upds(put_buf, 9999u, 0xDEADu);
    assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
    uint8_t d_dead[32] = {0xDE};
    khp2_r3_commit_t c_dead = {9999u, 1u};
    memcpy(c_dead.batch_digest, d_dead, 32u);
    assert(rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &c_dead, sizeof c_dead, NULL, 0u).status == KOVA_KHP2_ERR);
    assert(kova_khp2_root_active_epoch(root) == 1u);
    /* Disconnect mid-staging must abort & free staging so next client succeeds! */
    close(fd);
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    assert(rpc_r3(KOVA_KHP2_OP_HELLO, cookie, 16u, &hello, sizeof hello).status == KOVA_KHP2_OK);

    /* 6. ABORT leaves active epoch untouched */
    uint8_t digest2[32] = {0x22};
    khp2_r3_begin_t beg2 = {2u, 1u};
    assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &beg2, sizeof beg2, NULL, 0u).status == KOVA_KHP2_OK);
    fill_batch_upds(put_buf, 2u, 0xB002u);
    assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
    khp2_r3_tx_digest_t ab2 = {2u};
    memcpy(ab2.batch_digest, digest2, 32u);
    khp2_r3_reply_t ar = rpc_r3(KOVA_KHP2_OP_ABORT, &ab2, sizeof ab2, NULL, 0u);
    assert(ar.status == KOVA_KHP2_OK && ar.active_epoch == 1u);
    assert(kova_khp2_root_active_epoch(root) == 1u);

    /* 7. Concurrent reader stress: 100 multi-slot rev-3 commits over UDS with ZERO torn reads! */
    struct r3_reader_arg rarg = {.root = root};
    atomic_init(&rarg.stop, false);
    atomic_init(&rarg.checks, 0u);
    atomic_init(&rarg.torn_reads, 0u);
    pthread_t rthr;
    assert(pthread_create(&rthr, NULL, r3_reader_thread, &rarg) == 0);
    for (uint64_t step = 0; step < 100u; ++step) {
        uint64_t tx_id = 10u + step;
        uint64_t expected_ep = 1u + step;
        uint8_t d[32] = {0};
        memcpy(d, &tx_id, 8u);
        khp2_r3_begin_t b = {tx_id, expected_ep};
        assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &b, sizeof b, NULL, 0u).status == KOVA_KHP2_OK);
        fill_batch_upds(put_buf, tx_id, 0xC000u + step);
        assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
        khp2_r3_tx_digest_t p = {tx_id};
        memcpy(p.batch_digest, d, 32u);
        assert(rpc_r3(KOVA_KHP2_OP_PREPARE, &p, sizeof p, NULL, 0u).status == KOVA_KHP2_OK);
        khp2_r3_commit_t c = {tx_id, expected_ep};
        memcpy(c.batch_digest, d, 32u);
        khp2_r3_reply_t cr = rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &c, sizeof c, NULL, 0u);
        assert(cr.status == KOVA_KHP2_OK && cr.active_epoch == expected_ep + 1u);
    }
    atomic_store_explicit(&rarg.stop, true, memory_order_release);
    pthread_join(rthr, NULL);
    assert(atomic_load(&rarg.torn_reads) == 0u);
    assert(atomic_load(&rarg.checks) > 0u);
    assert(atomic_load(&r3_ctx_ptr->epoch) == 0u);

    /* Last commit was step=99 (0xC063, odd -> 111) */
    assert(kova_khp2_ctx_call_i32(r3_ctx_ptr, 0u, &call_out) == (int)KOVA_KHP2_OK && call_out == 111);

    /* P2(b): Full 1,024+ journal IPC ack & recovery cycle!
     * Currently journal has 2 entries (tx=1 acked, tx=2 unacked) + 100 entries (tx=10..109 unacked) = 102. */
    uint64_t next_tx = 200u;
    uint64_t cur_ep = kova_khp2_root_active_epoch(root);
    for (uint32_t j = 102u; j < 1024u; ++j) {
        uint8_t d[32] = {0};
        memcpy(d, &next_tx, 8u);
        khp2_r3_begin_t b = {next_tx, cur_ep};
        assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &b, sizeof b, NULL, 0u).status == KOVA_KHP2_OK);
        fill_batch_upds(put_buf, next_tx, 0xD000u + j);
        assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
        khp2_r3_commit_t c = {next_tx, cur_ep};
        memcpy(c.batch_digest, d, 32u);
        khp2_r3_reply_t cr = rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &c, sizeof c, NULL, 0u);
        assert(cr.status == KOVA_KHP2_OK && cr.active_epoch == cur_ep + 1u);
        cur_ep++;
        next_tx++;
    }
    /* Journal is full with 1,023 unacked + 1 acked (tx=1). Next tx evicts acked tx=1! */
    {
        uint8_t d[32] = {0};
        memcpy(d, &next_tx, 8u);
        khp2_r3_begin_t b = {next_tx, cur_ep};
        assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &b, sizeof b, NULL, 0u).status == KOVA_KHP2_OK);
        fill_batch_upds(put_buf, next_tx, 0xE000u);
        assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
        khp2_r3_commit_t c = {next_tx, cur_ep};
        memcpy(c.batch_digest, d, 32u);
        assert(rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &c, sizeof c, NULL, 0u).status == KOVA_KHP2_OK);
        cur_ep++;
        next_tx++;
    }
    /* Now ALL 1,024 entries are unacked -> next BEGIN MUST return BUDGET_EXCEEDED! */
    {
        khp2_r3_begin_t b = {next_tx, cur_ep};
        assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &b, sizeof b, NULL, 0u).status == KOVA_KHP2_BUDGET_EXCEEDED);
    }
    /* Wire OP_ACK for tx=2 allows tx 1,025+ to proceed while unacked tx=next_tx-1 stays retained! */
    assert(rpc_r3(KOVA_KHP2_OP_ACK, &ab2, sizeof ab2, NULL, 0u).status == KOVA_KHP2_OK);
    {
        uint64_t retained_tx = next_tx - 1u;
        uint8_t rd[32] = {0};
        memcpy(rd, &retained_tx, 8u);
        uint8_t d[32] = {0};
        memcpy(d, &next_tx, 8u);
        khp2_r3_begin_t b = {next_tx, cur_ep};
        assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &b, sizeof b, NULL, 0u).status == KOVA_KHP2_OK);
        fill_batch_upds(put_buf, next_tx, 0xE002u); /* even -> r3_fn_gen_b (222) */
        assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, put_buf, sizeof put_buf, NULL, 0u).status == KOVA_KHP2_OK);
        khp2_r3_commit_t c = {next_tx, cur_ep};
        memcpy(c.batch_digest, d, 32u);
        assert(rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &c, sizeof c, NULL, 0u).status == KOVA_KHP2_OK);
        assert(kova_khp2_ctx_call_i32(r3_ctx_ptr, 0u, &call_out) == (int)KOVA_KHP2_OK && call_out == 222);
        khp2_r3_tx_digest_t rq = {retained_tx};
        memcpy(rq.batch_digest, rd, 32u);
        sr = rpc_r3(KOVA_KHP2_OP_STATUS, &rq, sizeof rq, &srep, sizeof srep);
        assert(sr.status == KOVA_KHP2_OK && srep.state == 5u && srep.flags == 0u);
    }

    /* 8. HAZARD_SLOTS_FULL, race-free active_epoch under saturation, & GEN_TABLE_FULL bounds */
    uint64_t sat_expected_ep = kova_khp2_root_active_epoch(root);
    khp2_r3_pin_t all_pins[KOVA_KHP2_MAX_HAZARD_SLOTS];
    for (uint32_t i = 0; i < KOVA_KHP2_MAX_HAZARD_SLOTS; ++i) {
        assert(kova_khp2_root_acquire_pin(root, &all_pins[i]) == (int)KOVA_KHP2_OK);
    }
    khp2_r3_pin_t overflow_pin;
    assert(kova_khp2_root_acquire_pin(root, &overflow_pin) == (int)KOVA_KHP2_HAZARD_SLOTS_FULL);
    assert(kova_khp2_root_active_epoch(root) == sat_expected_ep);
    for (uint32_t i = 0; i < KOVA_KHP2_MAX_HAZARD_SLOTS; ++i) {
        assert(kova_khp2_root_release_pin(root, &all_pins[i]) == (int)KOVA_KHP2_OK);
    }

    /* Pin 63 distinct generations and verify 64th -> GEN_TABLE_FULL */
    khp2_r3_pin_t gen_pins[KOVA_KHP2_MAX_GENERATIONS - 1u];
    uint64_t base_ep = kova_khp2_root_active_epoch(root);
    for (uint32_t i = 0; i < KOVA_KHP2_MAX_GENERATIONS - 1u; ++i) {
        assert(kova_khp2_root_acquire_pin_in_slot(root, i, &gen_pins[i]) == (int)KOVA_KHP2_OK);
        void **tbl = calloc(16u, sizeof(void *));
        assert(tbl != NULL);
        tbl[0] = (void *)&r3_fn_gen_b;
        assert(kova_khp2_root_publish_next(root, base_ep + 1u + i, tbl, 16u) == (int)KOVA_KHP2_OK);
    }
    void **extra_tbl = calloc(16u, sizeof(void *));
    assert(extra_tbl != NULL);
    assert(kova_khp2_root_publish_next(root, base_ep + 100u, extra_tbl, 16u) == (int)KOVA_KHP2_GEN_TABLE_FULL);
    free(extra_tbl);
    for (uint32_t i = 0; i < KOVA_KHP2_MAX_GENERATIONS - 1u; ++i) {
        assert(kova_khp2_root_release_pin(root, &gen_pins[i]) == (int)KOVA_KHP2_OK);
    }

    /* P2(a): 57-bit saturating token exhaustion */
    assert(kova_khp2_root_advance_token(root, KOVA_KHP2_MAX_PIN_TOKEN) == (int)KOVA_KHP2_OK);
    khp2_r3_pin_t last_pin;
    assert(kova_khp2_root_acquire_pin(root, &last_pin) == (int)KOVA_KHP2_OK);
    khp2_r3_pin_t exhaust_pin;
    assert(kova_khp2_root_acquire_pin(root, &exhaust_pin) == (int)KOVA_KHP2_TOKEN_EXHAUSTED);
    assert(kova_khp2_root_release_pin(root, &last_pin) == (int)KOVA_KHP2_OK);

    /* P2(c): Shutdown drains a live reader hazard pin before freeing generations! */
    char drain_path[96];
    snprintf(drain_path, sizeof drain_path, "/tmp/kova-hp3-drain-%d.sock", getpid());
    keel_dev_ctx_t drain_ctx;
    assert(!keel_hp_init_v2(&drain_ctx, drain_path, cookie, NULL));
    assert(kova_khp2_ctx_init_rev3(&drain_ctx, 16u) == (int)KOVA_KHP2_OK);
    kova_dispatch_root_t *droot = kova_khp2_ctx_get_root(&drain_ctx);
    void **dtbl = calloc(16u, sizeof(void *));
    assert(dtbl != NULL);
    dtbl[0] = (void *)&r3_fn_gen_a;
    assert(kova_khp2_root_publish_next(droot, 1u, dtbl, 16u) == (int)KOVA_KHP2_OK);
    struct r3_drain_arg darg = {.root = droot};
    assert(kova_khp2_root_acquire_pin(droot, &darg.pin) == (int)KOVA_KHP2_OK);
    atomic_init(&darg.holding, false);
    atomic_init(&darg.released, false);
    atomic_init(&darg.observed_val, 0);
    pthread_t dthr;
    assert(pthread_create(&dthr, NULL, r3_drain_holder, &darg) == 0);
    while (!atomic_load_explicit(&darg.holding, memory_order_acquire)) sched_yield();
    keel_hp_shutdown(&drain_ctx, drain_path);
    assert(atomic_load_explicit(&darg.released, memory_order_acquire));
    assert(atomic_load(&darg.observed_val) == 111);
    pthread_join(dthr, NULL);
    char dlock_p[128];
    snprintf(dlock_p, sizeof dlock_p, "%s.lock", drain_path);
    unlink(dlock_p);

    close(fd);
    kova_khp2_ctx_release_root(root);
    keel_hp_shutdown(r3_ctx_ptr, r3_path);
    char lock_p[128];
    snprintf(lock_p, sizeof lock_p, "%s.lock", r3_path);
    unlink(lock_p);

    /* Production default resolver test: NO set_resolver() or register_target() hook!
     * Uses registered live export via keel_hp_register_export over real UDS IPC. */
    char prod_path[96];
    snprintf(prod_path, sizeof prod_path, "/tmp/kova-hp3-prod-%d.sock", getpid());
    keel_dev_ctx_t prod_ctx;
    assert(!keel_hp_init_v2(&prod_ctx, prod_path, cookie, NULL));
    assert(!keel_hp_register_export(&prod_ctx, "prod_fn_v1", (uintptr_t)&r3_fn_gen_a));
    r3_ctx_ptr = &prod_ctx;
    memcpy(path, prod_path, sizeof path);
    fd = dial();
    keel_hp_poll_once(r3_ctx_ptr, 1000);
    assert(rpc_r3(KOVA_KHP2_OP_HELLO, cookie, 16u, &hello, sizeof hello).status == KOVA_KHP2_OK);
    khp2_r3_begin_t pbeg = {1u, 0u};
    assert(rpc_r3(KOVA_KHP2_OP_BEGIN, &pbeg, sizeof pbeg, NULL, 0u).status == KOVA_KHP2_OK);
    uint8_t pput[sizeof(khp2_r3_put_hdr_t) + sizeof(khp2_r3_slot_upd_t)];
    memset(pput, 0, sizeof pput);
    khp2_r3_put_hdr_t pph = {1u, 1u, 0u};
    memcpy(pput, &pph, sizeof pph);
    khp2_r3_slot_upd_t *pupd = (khp2_r3_slot_upd_t *)(pput + sizeof pph);
    pupd->slot_id = 0u;
    memcpy(pupd->entry_symbol, "prod_fn_v1", 10u);
    assert(rpc_r3(KOVA_KHP2_OP_PUT_GRAPH, pput, sizeof pput, NULL, 0u).status == KOVA_KHP2_OK);
    uint8_t pd[32] = {0x55};
    khp2_r3_tx_digest_t pprep = {1u};
    memcpy(pprep.batch_digest, pd, 32u);
    assert(rpc_r3(KOVA_KHP2_OP_PREPARE, &pprep, sizeof pprep, NULL, 0u).status == KOVA_KHP2_OK);
    khp2_r3_commit_t pcom = {1u, 0u};
    memcpy(pcom.batch_digest, pd, 32u);
    khp2_r3_reply_t pcr = rpc_r3(KOVA_KHP2_OP_COMMIT_BATCH, &pcom, sizeof pcom, NULL, 0u);
    assert(pcr.status == KOVA_KHP2_OK && pcr.active_epoch == 1u);
    int32_t prod_val = 0;
    assert(kova_khp2_ctx_call_i32(r3_ctx_ptr, 0u, &prod_val) == (int)KOVA_KHP2_OK && prod_val == 111);
    assert(keel_hp_slot_entry(r3_ctx_ptr, 0u) == (uintptr_t)&r3_fn_gen_a);
    close(fd);
    keel_hp_shutdown(r3_ctx_ptr, prod_path);
    char plock_p[128];
    snprintf(plock_p, sizeof plock_p, "%s.lock", prod_path);
    unlink(plock_p);

    memcpy(path, saved_path, sizeof path);
    printf("KHP2-rev3 hazards=64 gens=64 journal=1024+ack commits=100+1024 reader_checks=%llu torn=0 token_exhaust+drain OK\n",
           (unsigned long long)atomic_load(&rarg.checks));
}
int main(void) {
    alarm(20);
    page = sysconf(_SC_PAGESIZE);
#if defined(__APPLE__) && defined(__aarch64__)
    assert(page == 16384);
#endif
    snprintf(path, sizeof path, "/tmp/kova-hp2-%d.sock", getpid());
    size_t used = 4;
    for (unsigned i = 0; i < 4097; i++) {
        symbols[i] = (keel_hp_symbol_t){used, 0, i, 0, 123 + i, &cells[i]};
        used += snprintf(pool + used, sizeof pool - used, i == 4096 ? "%0150u" : "fn%u", i) + 1;
    }
    keel_hp_manifest_t m = {4097, used, symbols, pool};
    assert(!keel_hp_init_v2(&ctx, path, cookie, &m));
    assert(!keel_hp_register_export(&ctx, "dynamic", 999));
    /* Compare real socket credentials to a deliberately different owner. */
    ctx.owner_uid++;
    fd = dial();
    keel_hp_poll_once(&ctx, 1000);
    assert(ctx.client_fd == -1);
    close(fd);
    ctx.owner_uid--;
    fd = dial();
    keel_hp_poll_once(&ctx, 1000);
    uint8_t wrong[16] = {0};
    assert(rpc(KEEL_HP_OP_HELLO, wrong, 16, NULL, 0).status == KEEL_HP_UNAUTHORIZED);
    close(fd);
    connect_verified();
    uint64_t addresses[2];
    assert(rpc(KEEL_HP_OP_RESOLVE_SYMBOLS, pool + symbols[4096].name, 151, addresses, 8).payload_len == 8 &&
           addresses[0] == 4219);
    assert(rpc(KEEL_HP_OP_RESOLVE_SYMBOLS, "dynamic\0malloc", 15, addresses, 16).payload_len == 16 &&
           addresses[0] == 999 && addresses[1]);
    subscribe(KEEL_HP_OP_COMMIT_BATCH);
    subscribe(KEEL_HP_OP_RELOAD_STATUS);
    subscribe(KEEL_HP_OP_ASSET_CHANGED);
    subscribe(KEEL_HP_OP_PREPARE_RESTART);
    framework();
    keel_hp_reservation_t slot;
    assert(reserve(page / 2, &slot).status == KEEL_HP_INVALID);
    publish(1, true);
    publish(1, false);
    uintptr_t old = keel_hp_slot_entry(&ctx, 4096);
    assert(reserve(KEEL_HP_BYTE_LIMIT, &slot).status == KEEL_HP_BUDGET_EXCEEDED);
    for (unsigned i = 2; i <= 1024; i++)
        publish(i, false);
    assert(reserve(page, &slot).status == KEEL_HP_BUDGET_EXCEEDED);
#if defined(__aarch64__) || defined(__x86_64__)
    assert(((int (*)(void))old)() == 42 && ((int (*)(void))keel_hp_slot_entry(&ctx, 4096))() == 42);
#else
    (void)old;
#endif
    close(fd);
    keel_hp_shutdown(&ctx, path);
    assert(!atexit(cleanup));
    bootstrap();
    test_rev3_and_hazard_dispatch();
    printf("KHP2 page=%zu slots=4097 batch=128 epochs=1024 replay/auth/events/budget OK\n", page);
}
