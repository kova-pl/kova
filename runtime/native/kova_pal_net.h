#pragma once

#include "rt_socket_internal.h"
#if defined(_WIN32)
#include <ws2tcpip.h>
#define KOVA_INET_PTON InetPtonA
#define KOVA_BIND_OPTION SO_EXCLUSIVEADDRUSE
#define KOVA_SHUT_READ SD_RECEIVE
#define KOVA_SHUT_BOTH SD_BOTH
#define KOVA_SHUT_WR SD_SEND
#define KOVA_RECV_FLAGS 0
#define KOVA_ACCEPT_ABORTED WSAECONNRESET
#else
#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <sys/uio.h>
#define KOVA_INET_PTON inet_pton
#define KOVA_BIND_OPTION SO_REUSEADDR
#define KOVA_SHUT_READ SHUT_RD
#define KOVA_SHUT_BOTH SHUT_RDWR
#define KOVA_SHUT_WR SHUT_WR
#define KOVA_RECV_FLAGS MSG_DONTWAIT
#define KOVA_ACCEPT_ABORTED ECONNABORTED
#endif

/* Negative nonblocking transfer results distinguish retry and reactor park. */
enum { KOVA_SOCKET_FAILED = -1, KOVA_SOCKET_PENDING = -2, KOVA_SOCKET_INTERRUPTED = -3 };
