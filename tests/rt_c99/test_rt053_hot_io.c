#include "rt_stackless_internal.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef _WIN32
#include <fcntl.h>
#include <sys/socket.h>
#include <unistd.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "hot_io:%d %s\n", __LINE__, #x); abort(); } } while (0)

enum { TURN = 65536, TOTAL = 3 * TURN + 19 };
static unsigned char source[TOTAL], copy[TOTAL];

static void transfer(bool cancel) {
    int pair[2];
    CHECK(!socketpair(AF_UNIX, SOCK_STREAM, 0, pair));
    int size = 2 * TURN;
    CHECK(!setsockopt(pair[0], SOL_SOCKET, SO_SNDBUF, &size, sizeof(size)));
    CHECK(!setsockopt(pair[1], SOL_SOCKET, SO_RCVBUF, &size, sizeof(size)));
    CHECK(!fcntl(pair[0], F_SETFL, O_NONBLOCK));
    CHECK(!fcntl(pair[1], F_SETFL, O_NONBLOCK));
    keel_task_ctx_t* ctx = keel_task_ctx_create(KEEL_ASYNC_FRAME_LIMIT);
    CHECK(ctx);
    int64_t result = -77;
    CHECK(keel_sl_tcp_send_bytes_init(ctx, pair[0], source, TOTAL, &result));
    size_t received = 0;
    for (int i = 0; i < 16; ++i) {
        int status = keel_sl_trampoline_run(ctx);
        CHECK(status == KEEL_POLL_READY || (ctx->park_kind == KEEL_SL_PARK_YIELD && result == -77));
        size_t before = received;
        for (;;) {
            ssize_t n = read(pair[1], copy + received, TOTAL - received);
            if (n <= 0) break;
            received += (size_t)n;
        }
        CHECK(received - before <= TURN);
        if (status == KEEL_POLL_READY) break;
        keel_sl_park_clear(ctx);
        if (cancel) atomic_store(&ctx->canceled, 1);
    }
    CHECK(result == (int64_t)received && received == (cancel ? TURN : TOTAL));
    CHECK(!memcmp(source, copy, received));
    atomic_store(&ctx->canceled, 0);
    CHECK(write(pair[0], source, TURN + 1) == TURN + 1);
    CHECK(!keel_sl_tcp_recv_bytes_init(ctx, pair[1], copy, TOTAL, 1, &result));
    CHECK(result == TURN && !memcmp(source, copy, TURN));
    CHECK(!keel_sl_tcp_recv_bytes_init(ctx, pair[1], copy, TOTAL, 0, &result));
    CHECK(result == TURN && !memcmp(source, copy, TURN));
    const char* text = NULL;
    if (keel_sl_tcp_recv_str_init(ctx, pair[1], TOTAL, &text)) {
        while (keel_sl_trampoline_run(ctx) == KEEL_POLL_PENDING) {
            CHECK(ctx->park_kind == KEEL_SL_PARK_YIELD);
            keel_sl_park_clear(ctx);
        }
    }
    CHECK(text && (unsigned char)text[0] == source[TURN] && !text[1]);
    free((void*)text);
    keel_task_ctx_free(ctx);
    close(pair[0]);
    close(pair[1]);
}
#endif

int main(void) {
#ifndef _WIN32
    for (size_t i = 0; i < TOTAL; ++i) source[i] = (unsigned char)(1 + i % 251);
    transfer(false);
    transfer(true);
#endif
    return 0;
}
