#pragma once

#include "rt_socket_internal.h"
#if defined(_WIN32)
#include <ws2tcpip.h>
#define KOVA_INET_PTON InetPtonA
#define KOVA_BIND_OPTION SO_EXCLUSIVEADDRUSE
#define KOVA_SHUT_READ SD_RECEIVE
#define KOVA_SHUT_BOTH SD_BOTH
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
#define KOVA_ACCEPT_ABORTED ECONNABORTED
#endif
