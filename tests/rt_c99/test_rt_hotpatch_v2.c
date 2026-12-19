#ifdef NDEBUG
#undef NDEBUG
#endif
#include "keel/runtime/rt_hotpatch.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <time.h>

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
    printf("KHP2 page=%zu slots=4097 batch=128 epochs=1024 replay/auth/events/budget OK\n", page);
}
