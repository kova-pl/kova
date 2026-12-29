// Linux: compile standalone with -ffunction-sections -Wl,--gc-sections.
// Deterministic SQ head advances, even on machines that disable io_uring.
#define _GNU_SOURCE
#include <assert.h>
#include <stdarg.h>
#include <unistd.h>
static long mock_enter(long number, ...);
#define syscall mock_enter
#include "../../../runtime/native/rt_io.c"
#undef syscall

static _Atomic unsigned head, tail;
static unsigned wakes, calls;
static unsigned fail_call;

bool kova_pal_poll_signal(const intptr_t handles[3]) {
    (void)handles;
    ++wakes;
    return true;
}

static long mock_enter(long number, ...) {
    assert(number == SYS_io_uring_enter);
    va_list args;
    va_start(args, number);
    assert(va_arg(args, int) == 4);
    unsigned n = va_arg(args, unsigned);
    va_end(args);
    assert(n > 0 && n <= 16 && n <= tail - head);
    ++calls;
    if (calls == fail_call || calls == 1) {
        errno = calls == fail_call ? EBADF : EINTR;
        return -1;
    }
    if (calls == 2) n = 3;
    head += n;
    return n;
}

int main(void) {
    struct io_uring_sqe entries[32];
    unsigned indices[32];
    head = tail = UINT_MAX - 8;
    pal_linear backend = {.ring = {.fd = 4, .sq_head = &head, .sq_tail = &tail,
        .sq_mask = 31, .sq_array = indices, .sqes = entries}};
    pal_file file = {.fd = 7};
    kova_pal_io_cqe result;
    for (unsigned i = 1; i <= 31; ++i)
        assert(kova_pal_file_submit(&backend, &file, 0, 0, 0, i, false) == 0);
    assert(kova_pal_file_cancel(&backend, &file, 31));
    assert(!kova_pal_file_cancel(&backend, &file, 31));
    assert(wakes == 1 && calls == 0);
    assert(linear_uring_flush(&backend.ring, &result));
    assert(head == tail && calls == 4);
    for (unsigned i = 0; i < 32; ++i) {
        unsigned slot = (head + i) & 31;
        assert(indices[slot] == slot);
        assert(entries[slot].user_data == (i == 31 ? 0 : i + 1));
    }
    // A short enter followed by a hard error must retire only the first
    // unconsumed ticket, leaving the rest (including a cancel) in order.
    calls = 1;
    fail_call = 3;
    for (unsigned i = 1; i <= 31; ++i)
        assert(kova_pal_file_submit(&backend, &file, 0, 0, 0, 100 + i, false) == 0);
    assert(kova_pal_file_cancel(&backend, &file, 131));
    assert(wakes == 2);
    assert(kova_pal_uring_pop(&backend, &result) && result.id == 104 && !result.retry_cancel);
    assert(result.error == KEEL_IO_CLOSED && tail - head == 28);
    for (unsigned i = 0; i < 27; ++i)
        assert(entries[(head + i) & 31].user_data == 105 + i);
    assert(entries[(tail - 1) & 31].addr == 131);
    assert(linear_uring_flush(&backend.ring, &result) && head == tail);

    // A failed enter is neither an acknowledgment nor the original completion.
    // Preserve the target even when compaction overwrites its SQE.
    fail_call = calls + 1;
    assert(kova_pal_file_cancel(&backend, &file, 105));
    assert(kova_pal_file_cancel(&backend, &file, 106));
    assert(kova_pal_uring_pop(&backend, &result) && result.retry_cancel && result.id == 105);
    assert(result.error == KEEL_IO_CLOSED && tail - head == 1);
    assert(entries[head & 31].addr == 106);
    assert(kova_pal_file_cancel(&backend, &file, result.id));
    assert(entries[(tail - 1) & 31].addr == 105);
    assert(linear_uring_flush(&backend.ring, &result) && head == tail);

    // Real CQEs must clear the retry tag even when the cancel itself failed.
    _Atomic unsigned cq_head = 0, cq_tail = 2;
    struct io_uring_cqe cqes[2] = {{.res = -ENOENT}, {.user_data = 105, .res = 7}};
    backend.ring.cq_head = &cq_head;
    backend.ring.cq_tail = &cq_tail;
    backend.ring.cq_mask = 1;
    backend.ring.cqes = cqes;
    assert(kova_pal_uring_pop(&backend, &result) && !result.retry_cancel && result.id == 0);
    assert(kova_pal_uring_pop(&backend, &result) && !result.retry_cancel && result.id == 105);
    assert(result.transferred == 7 && !kova_pal_uring_pop(&backend, &result));
}
