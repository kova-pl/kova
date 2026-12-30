#include "kova/runtime/rt_http_tls.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_io.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

extern int64_t kova_http_step_send_parts(int64_t, const void *, int64_t, const void *, int64_t,
                                         int64_t *, uint64_t, int64_t *, uint32_t *, uint64_t *);
extern int64_t kova_http_wire_take_into(int64_t, void *, int64_t);

int main(void) {
    int fd[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, fd) == 0);
    assert(fcntl(fd[0], F_SETFL, O_NONBLOCK) == 0);
    int64_t wire = keel_http_wire_open(fd[0], 0, "local");
    assert(wire > 0);
    keel_http_wire_timeouts(wire, 1000000000, 1000000000);

    const char data[] = "a\0bnext";
    char out[sizeof data] = {0};
    assert(write(fd[1], data, 7) == 7);
    assert(keel_http_wire_read_to_close(wire, 7) == 7);
    assert(kova_http_wire_take_into(wire, out, 3) == 3);
    assert(keel_http_wire_buffer_capacity(wire) > 0);
    assert(kova_http_wire_take_into(wire, out + 3, 4) == 4);
    assert(memcmp(data, out, sizeof data) == 0);
    assert(keel_http_wire_buffer_capacity(wire) == 0);

    char block[8192] = {0};
    while (write(fd[0], block, sizeof block) > 0) {}
    assert(errno == EAGAIN || errno == EWOULDBLOCK);
    int64_t sent = 0, wait_fd = -1;
    uint32_t events = 0;
    uint64_t deadline = 1;
#define STEP(pending) kova_http_step_send_parts(wire, block, sizeof block, NULL, 0, \
                         &sent, pending, &wait_fd, &events, &deadline)
    assert(STEP(0) == -2 && deadline > 1 && wait_fd == fd[0] && events == KEEL_REACTOR_WRITE);
    const uint64_t first = deadline;
    deadline = 0;
    assert(STEP(first) == -2 && deadline == first && sent == 0);
    assert(STEP(1) == KEEL_HTTP_TIMED_OUT);

    keel_cancel_state_t token;
    keel_cancel_init(&token, NULL, 0);
    keel_context_frame_t *frame = keel_current_frame();
    keel_cancel_state_t *prior = frame->cancel_state;
    frame->cancel_state = &token;
    keel_cancel_trigger(&token);
    assert(STEP(first) == KEEL_HTTP_CANCELED && sent == 0);
    frame->cancel_state = prior;
    assert(STEP(0) == -2 && deadline > first);
    keel_http_wire_destroy(wire);
    assert(STEP(first) == KEEL_HTTP_IO_FAILED);
    close(fd[1]);
}
