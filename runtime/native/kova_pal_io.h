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
