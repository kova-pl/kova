#define _POSIX_C_SOURCE 200809L

#include "keel/runtime/rt_io.h"

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum { BLOCK_BYTES = 4096, FILE_BLOCKS = 256, BATCH_DEPTH = 16 };

static void require(bool condition, const char *message) {
    if (!condition) {
        fprintf(stderr, "%s\n", message);
        exit(1);
    }
}

static const char *backend_name(keel_io_backend_t backend) {
    switch (backend) {
        case KEEL_IO_BACKEND_EPOLL: return "epoll";
        case KEEL_IO_BACKEND_IO_URING: return "io_uring";
        case KEEL_IO_BACKEND_KQUEUE: return "kqueue";
        default: return "unknown";
    }
}

static uint64_t now_ns(void) {
    struct timespec now;
    require(clock_gettime(CLOCK_MONOTONIC, &now) == 0, "read monotonic clock");
    return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
}

static void measure(keel_io_loop_t *loop, const char *backend, const char *path, uint64_t reads) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    require(fd >= 0, "open benchmark fixture");
    keel_iobuf_t *buffers[BATCH_DEPTH];
    for (size_t i = 0; i < BATCH_DEPTH; ++i) {
        buffers[i] = keel_iobuf_alloc(BLOCK_BYTES);
        require(buffers[i] != NULL, "allocate Keel I/O buffer");
    }
    uint64_t elapsed = 0, checksum = 0;
    for (uint64_t offset = 0; offset < reads;) {
        size_t depth = reads - offset < BATCH_DEPTH ? (size_t)(reads - offset) : BATCH_DEPTH;
        keel_inflight_io_t *pending[BATCH_DEPTH];
        uint64_t started = now_ns();
        for (size_t i = 0; i < depth; ++i) {
            uint64_t block = (offset + i) % FILE_BLOCKS;
            pending[i] = keel_io_submit_read(loop, fd, &buffers[i], block * BLOCK_BYTES);
            require(pending[i] != NULL, "submit positional read");
        }
        for (size_t i = 0; i < depth; ++i) {
            keel_io_result_t result;
            require(keel_io_await_inflight(pending[i], &result, &buffers[i]) == KEEL_IO_OK &&
                    result.error == KEEL_IO_OK && result.transferred == BLOCK_BYTES,
                    "complete full positional read");
        }
        elapsed += now_ns() - started;

        for (size_t i = 0; i < depth; ++i) {
            unsigned char expected[BLOCK_BYTES];
            int byte = (int)((offset + i) % FILE_BLOCKS);
            memset(expected, byte, sizeof(expected));
            const void *data = keel_iobuf_data(buffers[i]);
            require(data && memcmp(data, expected, sizeof(expected)) == 0, "verify positional read bytes");
            checksum += (uint64_t)byte * BLOCK_BYTES;
        }
        offset += depth;
    }
    for (size_t i = 0; i < BATCH_DEPTH; ++i) {
        require(keel_iobuf_free(buffers[i]), "release Keel I/O buffer");
    }
    require(close(fd) == 0, "close benchmark fixture");
    printf("file %s %" PRIu64 " %" PRIu64 " %" PRIu64 "\n", backend, reads, elapsed, checksum);
}

int main(int argc, char **argv) {
    bool probe = argc == 2 && strcmp(argv[1], "--probe") == 0;
    require(probe || argc == 3, "usage: file_io --probe | FIXTURE READS");
    keel_io_loop_t *loop = keel_io_loop_create();
    require(loop != NULL, "create Keel positional file I/O loop");
    const char *backend = backend_name(keel_io_loop_backend(loop));
    if (probe) {
        puts(backend);
    } else {
        char *end;
        errno = 0;
        uint64_t reads = strtoull(argv[2], &end, 10);
        require(!errno && argv[2][0] >= '1' && argv[2][0] <= '9' && !*end &&
                reads <= UINT64_MAX / (FILE_BLOCKS * BLOCK_BYTES), "invalid read count");
        measure(loop, backend, argv[1], reads);
    }
    require(keel_io_loop_destroy(loop), "destroy Keel positional file I/O loop");
    return 0;
}
