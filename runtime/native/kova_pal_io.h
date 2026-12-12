#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* Scalar leaves never suspend a Kova task. Negative socket results encode
 * failure (-1), interrupted (-2), or would block / connect pending (-3). */
int64_t kova_pal_socket_open(bool datagram);
bool kova_pal_socket_bind(int64_t fd, int64_t port, bool listener);
int64_t kova_pal_socket_port(int64_t fd);
int64_t kova_pal_socket_connect(int64_t fd, int64_t port);
bool kova_pal_socket_connected(int64_t fd);
int64_t kova_pal_socket_accept(int64_t fd);
int64_t kova_pal_socket_send(int64_t fd, const char* data, int32_t size, int64_t port);
int64_t kova_pal_socket_recv(int64_t fd, char* data, int32_t size, bool peek, bool datagram);
size_t kova_pal_socket_readable(int64_t fd);
int32_t kova_pal_socket_close(int64_t fd);

/* Reactor records contain only OS arguments and returned readiness. */
typedef struct {
    intptr_t fd;
    uintptr_t generation;
    uint32_t events;
    int32_t status;
} kova_pal_poll_event;
typedef struct {
    intptr_t fd;
    uintptr_t generation;
    uint32_t events;
    uint32_t enabled;
} kova_pal_poll_change;

int32_t kova_pal_poll_kind(void);
bool kova_pal_poll_open(intptr_t handles[3]);
void kova_pal_poll_close(const intptr_t handles[3]);
bool kova_pal_poll_signal(const intptr_t handles[3]);
int32_t kova_pal_poll_ctl(const intptr_t handles[3], intptr_t fd, uintptr_t generation,
                         uint32_t events, uint32_t enabled);
int32_t kova_pal_poll_wait(const intptr_t handles[3], const kova_pal_poll_change* changes,
                          int32_t count, kova_pal_poll_event* events, uint64_t ns);
size_t kova_pal_wsapoll_size(void);
int32_t kova_pal_wsapoll(void* storage, kova_pal_poll_event* events, uint32_t count, uint64_t ns);
uintptr_t kova_pal_io_once(int32_t index, uintptr_t (*initialize)(void));
void kova_pal_io_record_poll(bool nonblocking, bool empty);
