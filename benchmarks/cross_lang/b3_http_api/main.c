#include "../order/order.h"

#include <arpa/inet.h>
#include <errno.h>
#include <netinet/tcp.h>
#include <pthread.h>
#include <signal.h>
#include <strings.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

enum { HEAD_LIMIT = 4096, BODY_LIMIT = 300 };

static bool read_line(FILE *input, char *line, size_t *remaining) {
    if (*remaining < 2 || !fgets(line, (int)*remaining + 1, input)) return false;
    size_t n = strlen(line);
    if (n < 2 || memcmp(line + n - 2, "\r\n", 2) != 0) return false;
    *remaining -= n;
    line[n - 2] = '\0';
    return true;
}

static char *trim_header(char *value) {
    value += strspn(value, " \t");
    size_t n = strlen(value);
    while (n && (value[n - 1] == ' ' || value[n - 1] == '\t')) value[--n] = '\0';
    return value;
}

static bool send_all(int fd, const char *data, size_t n) {
    while (n) {
        ssize_t sent = send(fd, data, n, 0);
        if (sent < 0 && errno == EINTR) continue;
        if (sent <= 0) return false;
        data += sent;
        n -= (size_t)sent;
    }
    return true;
}

// Sequential HTTP/1.1 exchanges on one buffered connection per worker.
static bool exchange(FILE *input, int fd) {
    char line[HEAD_LIMIT + 1];
    size_t remaining = HEAD_LIMIT;
    if (!read_line(input, line, &remaining)) return false;
    char *method = line;
    char *target = strchr(method, ' ');
    if (!target) return false;
    *target++ = '\0';
    char *version = strchr(target, ' ');
    if (!version) return false;
    *version++ = '\0';
    if (!*method || !*target || strcmp(version, "HTTP/1.1") != 0) return false;
    bool order_route = strcmp(method, "POST") == 0 && strcmp(target, "/orders") == 0;

    bool host = false, has_length = false, keep = true;
    size_t length = 0;
    for (;;) {
        if (!read_line(input, line, &remaining)) return false;
        if (!*line) break;
        char *value = strchr(line, ':');
        if (!value || value == line) return false;
        *value++ = '\0';
        value = trim_header(value);
        if (strcasecmp(line, "Content-Length") == 0) {
            if (has_length || *value < '0' || *value > '9') return false;
            char *end;
            unsigned long parsed = strtoul(value, &end, 10);
            if (*end || parsed > BODY_LIMIT) return false;
            length = (size_t)parsed;
            has_length = true;
        } else if (strcasecmp(line, "Transfer-Encoding") == 0) {
            return false;
        } else if (strcasecmp(line, "Host") == 0) {
            if (host || !*value) return false;
            host = true;
        } else if (strcasecmp(line, "Connection") == 0) {
            char *token;
            while ((token = strsep(&value, ","))) {
                if (strcasecmp(trim_header(token), "close") == 0) keep = false;
            }
        }
    }
    if (!host) return false;

    char body[BODY_LIMIT + 1];
    if (fread(body, 1, length, input) != length) return false;
    body[length] = '\0';
    const char *status = "404 Not Found", *type = "text/plain; charset=utf-8", *content = "not found";
    char *formatted = NULL;
    if (order_route) {
        Order order;
        if (!memchr(body, '\0', length) && parse_order(body, &order)) {
            status = "201 Created";
            type = "application/json";
            formatted = format_order(order);
            content = formatted;
            free(order.sku);
        } else {
            status = "400 Bad Request";
            content = "invalid order";
        }
    }
    char wire[512];
    int n = snprintf(wire, sizeof(wire),
                     "HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %zu\r\nConnection: %s\r\n\r\n%s",
                     status, type, strlen(content), keep ? "keep-alive" : "close", content);
    free(formatted);
    return n > 0 && (size_t)n < sizeof(wire) && send_all(fd, wire, (size_t)n) && keep;
}

static void *serve(void *arg) {
    int listener = *(const int *)arg;
    const int one = 1;
    const struct timeval timeout = { .tv_sec = 10 };
    for (;;) {
        int fd = accept(listener, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            perror("accept");
            exit(1);
        }
        FILE *input = NULL;
        if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) == 0 &&
            setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0 &&
            setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) == 0) {
            input = fdopen(fd, "r");
        }
        if (input) {
            while (exchange(input, fd)) {}
            fclose(input);
        } else {
            close(fd);
        }
    }
}

int main(void) {
    const char *width = getenv("BENCH_HTTP_WORKERS");
    char *end;
    long workers = width ? strtol(width, &end, 10) : 0;
    if (workers < 1 || workers > 1024 || *end) return 1;
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) return 1;
    int listener = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in address = { .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK) };
    socklen_t address_size = sizeof(address);
    if (listener < 0 || bind(listener, (struct sockaddr *)&address, address_size) != 0 ||
        listen(listener, SOMAXCONN) != 0 || getsockname(listener, (struct sockaddr *)&address, &address_size) != 0) {
        perror("listen on loopback");
        return 1;
    }
    pthread_t *threads = calloc((size_t)workers, sizeof(*threads));
    if (!threads) return 1;
    for (long i = 0; i < workers; ++i) {
        if (pthread_create(&threads[i], NULL, serve, &listener) != 0) return 1;
    }
    printf("ready %u\n", (unsigned)ntohs(address.sin_port));
    fflush(stdout);
    for (long i = 0; i < workers; ++i) pthread_join(threads[i], NULL);
    free(threads);
    close(listener);
    return 0;
}
