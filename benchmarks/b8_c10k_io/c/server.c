#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/tcp.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/event.h>
#include <sys/socket.h>
#include <unistd.h>

// The client sends one bodyless request at a time. Each connection is armed
// for exactly one filter while reading, waiting on its timer, or writing.
typedef struct {
    int fd;
    int seed;
    size_t used, sent, length;
    char request[512];
    char response[192];
} Connection;

static void fail(const char *operation) {
    perror(operation);
    exit(1);
}

static void arm(int queue, int fd, short filter, unsigned flags, intptr_t data, Connection *conn) {
    struct kevent change;
    EV_SET(&change, (uintptr_t)fd, filter, flags, 0, data, conn);
    int result;
    do {
        result = kevent(queue, &change, 1, NULL, 0, NULL);
    } while (result < 0 && errno == EINTR);
    if (result < 0) fail("kevent change");
}

static void nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0) fail("fcntl");
}

static void accept_connections(int queue, int listener) {
    for (;;) {
        int fd = accept(listener, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            fail("accept");
        }
        nonblocking(fd);
        int one = 1;
        if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) ||
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one))) fail("setsockopt");
        Connection *conn = calloc(1, sizeof(*conn));
        if (!conn) fail("calloc");
        conn->fd = fd;
        arm(queue, fd, EVFILT_READ, EV_ADD | EV_DISPATCH, 0, conn);
    }
}

static bool flush_response(int queue, Connection *conn) {
    while (conn->sent < conn->length) {
        ssize_t size = send(conn->fd, conn->response + conn->sent, conn->length - conn->sent, 0);
        if (size < 0 && errno == EINTR) continue;
        if (size < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            arm(queue, conn->fd, EVFILT_WRITE, EV_ADD | EV_ONESHOT, 0, conn);
            return true;
        }
        if (size <= 0) return false;
        conn->sent += (size_t)size;
    }
    conn->used = 0;
    arm(queue, conn->fd, EVFILT_READ, EV_ENABLE, 0, conn);
    return true;
}

static bool respond(int queue, Connection *conn) {
    char body[32] = "{\"ok\":true}";
    if (conn->seed) {
        snprintf(body, sizeof(body), "{\"checksum\":%d}", (conn->seed * 6789 + 17) % 1000003);
    }
    int length = snprintf(conn->response, sizeof(conn->response),
                          "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                          "Content-Length: %zu\r\nConnection: keep-alive\r\n\r\n%s",
                          strlen(body), body);
    if (length < 0 || (size_t)length >= sizeof(conn->response)) return false;
    conn->length = (size_t)length;
    conn->sent = 0;
    return flush_response(queue, conn);
}

static bool read_request(int queue, Connection *conn) {
    static const char heartbeat[] = "GET /heartbeat HTTP/1.1\r\n";
    static const char delayed[] = "GET /io?";
    static const char version[] = " HTTP/1.1\r\n";
    while (conn->used < sizeof(conn->request) - 1) {
        ssize_t size = recv(conn->fd, conn->request + conn->used,
                            sizeof(conn->request) - 1 - conn->used, 0);
        if (size < 0 && errno == EINTR) continue;
        if (size < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            arm(queue, conn->fd, EVFILT_READ, EV_ENABLE, 0, conn);
            return true;
        }
        if (size <= 0) return false;
        conn->used += (size_t)size;
        conn->request[conn->used] = '\0';
        char *end = strstr(conn->request, "\r\n\r\n");
        if (!end) continue;
        if (end + 4 != conn->request + conn->used) return false;
        const char *line = conn->request;
        if (strncmp(line, heartbeat, sizeof(heartbeat) - 1) == 0) {
            conn->seed = 0;
            return respond(queue, conn);
        }
        if (strncmp(line, delayed, sizeof(delayed) - 1) != 0) return false;
        const char *seed = line + sizeof(delayed) - 1;
        if (strspn(seed, "0123456789") != 5 || strncmp(seed + 5, version, sizeof(version) - 1) != 0) {
            return false;
        }
        conn->seed = atoi(seed);
        if (conn->seed < 12345 || conn->seed > 12352) return false;
        // With no unit flags, kqueue timer data is in milliseconds.
        arm(queue, conn->fd, EVFILT_TIMER, EV_ADD | EV_ONESHOT, 5, conn);
        return true;
    }
    return false;
}

int main(void) {
    int listener = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in address = {
        .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    socklen_t length = sizeof(address);
    if (listener < 0 || bind(listener, (struct sockaddr *)&address, length) ||
        listen(listener, SOMAXCONN) || getsockname(listener, (struct sockaddr *)&address, &length)) {
        fail("listen on loopback");
    }
    nonblocking(listener);
    int queue = kqueue();
    if (queue < 0) fail("kqueue");
    arm(queue, listener, EVFILT_READ, EV_ADD, 0, NULL);
    printf("ready %u\n", (unsigned)ntohs(address.sin_port));
    fflush(stdout);

    struct kevent events[128];
    for (;;) {
        int count = kevent(queue, NULL, 0, events, 128, NULL);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0) fail("kevent wait");
        for (int i = 0; i < count; ++i) {
            struct kevent event = events[i];
            if (event.flags & EV_ERROR) {
                errno = (int)event.data;
                fail("kevent event");
            }
            Connection *conn = event.udata;
            if (!conn) {
                accept_connections(queue, listener);
                continue;
            }
            bool keep;
            switch (event.filter) {
                case EVFILT_READ: keep = read_request(queue, conn); break;
                case EVFILT_TIMER: keep = respond(queue, conn); break;
                case EVFILT_WRITE: keep = flush_response(queue, conn); break;
                default: abort();
            }
            if (!keep) {
                close(conn->fd);
                free(conn);
            }
        }
    }
}
