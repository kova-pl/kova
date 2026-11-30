/* Private to transport.inc. POSIX support runs the same TLS engine in tests. */
#include <limits.h>
#include <stdio.h>
#include <wchar.h>

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
typedef SOCKET obs_socket_t;
typedef HMODULE obs_module_t;
typedef int obs_socklen_t;
typedef wchar_t obs_path_char_t;
#define OBS_INVALID_SOCKET INVALID_SOCKET
#define OBS_NET(name) obs_net.name
#define OBS_NET_SYMBOLS(X) \
    X(int, WSAStartup, (WORD, LPWSADATA)) \
    X(int, WSACleanup, (void)) \
    X(int, WSAGetLastError, (void)) \
    X(int, WSAPoll, (LPWSAPOLLFD, ULONG, INT)) \
    X(SOCKET, socket, (int, int, int)) \
    X(int, closesocket, (SOCKET)) \
    X(int, ioctlsocket, (SOCKET, long, u_long *)) \
    X(int, setsockopt, (SOCKET, int, int, const char *, int)) \
    X(int, bind, (SOCKET, const struct sockaddr *, int)) \
    X(int, listen, (SOCKET, int)) \
    X(int, getsockname, (SOCKET, struct sockaddr *, int *)) \
    X(SOCKET, accept, (SOCKET, struct sockaddr *, int *)) \
    X(int, recv, (SOCKET, char *, int, int)) \
    X(int, send, (SOCKET, const char *, int, int))
static struct {
#define OBS_NET_FIELD(result, name, args) result (WSAAPI *name) args;
    OBS_NET_SYMBOLS(OBS_NET_FIELD)
#undef OBS_NET_FIELD
} obs_net;
static obs_module_t obs_load(const wchar_t *dir, const wchar_t *name) {
    wchar_t path[1024];
    int n = swprintf(path, sizeof(path) / sizeof(*path), L"%ls/%ls", dir, name);
    return n > 0 && (size_t)n < sizeof(path) / sizeof(*path) ?
        LoadLibraryExW(path, NULL, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS) : NULL;
}
static void obs_unload(obs_module_t module) { FreeLibrary(module); }
static bool obs_symbol(obs_module_t module, const char *name, void *out, size_t size) {
    FARPROC address = GetProcAddress(module, name);
    if (!address || size != sizeof(address)) return false;
    memcpy(out, &address, size);
    return true;
}
static uint64_t obs_transport_now(void) { return GetTickCount64(); }
static void obs_socket_close(obs_socket_t fd) { OBS_NET(closesocket)(fd); }
static bool obs_socket_prepare(obs_socket_t fd) {
    u_long nonblocking = 1;
    return SetHandleInformation((HANDLE)fd, HANDLE_FLAG_INHERIT, 0) &&
           OBS_NET(ioctlsocket)(fd, FIONBIO, &nonblocking) == 0;
}
static bool obs_retry(void) {
    int error = OBS_NET(WSAGetLastError)();
    return error == WSAEWOULDBLOCK || error == WSAEINTR;
}
#else
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <poll.h>
#include <pthread.h>
typedef int obs_socket_t;
typedef void *obs_module_t;
typedef socklen_t obs_socklen_t;
typedef char obs_path_char_t;
#define OBS_INVALID_SOCKET (-1)
#define OBS_NET(name) name
static obs_module_t obs_load(const char *dir, const char *name) {
    char path[1024];
    int n = snprintf(path, sizeof(path), "%s/%s", dir, name);
    return n > 0 && (size_t)n < sizeof(path) ? dlopen(path, RTLD_NOW | RTLD_LOCAL) : NULL;
}
static void obs_unload(obs_module_t module) { dlclose(module); }
static bool obs_symbol(obs_module_t module, const char *name, void *out, size_t size) {
    void *address = dlsym(module, name);
    if (!address || size != sizeof(address)) return false;
    memcpy(out, &address, size);
    return true;
}
static uint64_t obs_transport_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return UINT64_MAX;
    return (uint64_t)ts.tv_sec * 1000 + (uint64_t)ts.tv_nsec / 1000000;
}
static void obs_socket_close(obs_socket_t fd) { close(fd); }
static bool obs_socket_prepare(obs_socket_t fd) {
#if defined(SO_NOSIGPIPE)
    const int enabled = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) != 0) return false;
#endif
    return fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 && fcntl(fd, F_SETFL, O_NONBLOCK) == 0;
}
static bool obs_retry(void) { return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR; }
#endif

static bool obs_socket_wait(obs_socket_t fd, short events, uint64_t end) {
    for (;;) {
        uint64_t now = obs_transport_now();
        if (now >= end) return false;
        int left = (int)(end - now);
#if defined(_WIN32)
        WSAPOLLFD pollfd = {fd, events, 0};
        int result = OBS_NET(WSAPoll)(&pollfd, 1, left);
#else
        struct pollfd pollfd = {fd, events, 0};
        int result = poll(&pollfd, 1, left);
#endif
        if (result > 0) return (pollfd.revents & (events | POLLERR | POLLHUP)) != 0;
        if (result == 0 || !obs_retry()) return false;
    }
}
