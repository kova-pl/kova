#include "keel/runtime/rt_http_tls.h"

#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_io.h"
#include "keel/runtime/rt_mem.h"
#include "keel/runtime/rt_tls_dyn.h"

#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include <winsock2.h>
#else
#include <errno.h>
#include <sys/socket.h>
#endif

#define HTTP_HEAD_LIMIT 32768
#define HTTP_BODY_LIMIT 1048576
#define HTTP_BUFFER_SIZE 16384
#define HTTP_WIRE_LIMIT (HTTP_HEAD_LIMIT + HTTP_BODY_LIMIT)
#define HTTP_CLOSE_NS 100000000

typedef struct {
    int64_t fd;
    int64_t tls;
    int64_t tcp_writer;
    int64_t flags;
    uint64_t header_ns;
    uint64_t idle_ns;
    int32_t error;
    size_t start;
    size_t end;
    size_t capacity;
    char* data;
    char inline_data[HTTP_BUFFER_SIZE];
    char host[];
} http_wire_t;

static uint64_t deadline_after(uint64_t ns) {
    if (!ns) return 0;
    uint64_t now = keel_monotonic_now_ns();
    return ns > UINT64_MAX - now ? UINT64_MAX : now + ns;
}

static http_wire_t* wire_handle(int64_t handle) {
    return (http_wire_t*)(intptr_t)handle;
}

int64_t keel_http_wire_open(int64_t fd, int64_t tls, const char* host) {
    size_t host_size = host ? strlen(host) : 0;
    if (host_size > HTTP_HEAD_LIMIT - sizeof("Host: []:")) goto failed;
    http_wire_t* wire = malloc(sizeof(*wire) + (host ? host_size + sizeof("Host: []:") : sizeof("Host: 127.0.0.1:")));
    if (!wire) goto failed;
    wire->tcp_writer = 0;
    if (!tls) {
        wire->tcp_writer = keel_http_conn_create(fd);
        if (!wire->tcp_writer) {
            free(wire);
            return 0; /* The legacy writer closed fd on failure. */
        }
    }
    wire->fd = fd;
    wire->tls = tls;
    wire->flags = 1;
    wire->header_ns = wire->idle_ns = 0;
    wire->error = 0;
    wire->start = wire->end = 0;
    wire->capacity = sizeof(wire->inline_data);
    wire->data = wire->inline_data;
    if (host) {
        snprintf(wire->host, host_size + sizeof("Host: []:"),
                 strchr(host, ':') ? "Host: [%s]:" : "Host: %s:", host);
    } else {
        memcpy(wire->host, "Host: 127.0.0.1:", sizeof("Host: 127.0.0.1:"));
    }
    return (int64_t)(intptr_t)wire;

failed:
    if (tls) keel_tls_close(tls, deadline_after(HTTP_CLOSE_NS));
    else keel_tcp_close(fd);
    return 0;
}

void keel_http_wire_disconnect(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return;
    if (wire->tls) keel_tls_close(wire->tls, deadline_after(HTTP_CLOSE_NS));
    else keel_http_conn_disconnect(wire->tcp_writer);
    wire->fd = -1;
}

void keel_http_wire_destroy(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    keel_http_wire_disconnect(handle);
    keel_http_conn_destroy(wire->tcp_writer);
    if (wire->data != wire->inline_data) free(wire->data);
    free(wire);
}

int64_t keel_http_wire_tcp_writer(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->tcp_writer : 0;
}

const char* keel_http_wire_host(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->host : "";
}

int64_t keel_http_wire_flags(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->flags : 0;
}

void keel_http_wire_set_flags(int64_t handle, int64_t flags) {
    http_wire_t* wire = wire_handle(handle);
    wire->flags = flags;
    if (wire->tcp_writer) keel_http_conn_set_request_flags(wire->tcp_writer, flags);
}

int32_t keel_http_wire_error(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire ? wire->error : KEEL_HTTP_IO_FAILED;
}

int32_t keel_http_wire_opened(int64_t handle) {
    http_wire_t* wire = wire_handle(handle);
    return wire && wire->fd >= 0;
}

void keel_http_wire_timeouts(int64_t handle, uint64_t header_ns, uint64_t idle_ns) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire) return;
    wire->header_ns = header_ns;
    wire->idle_ns = idle_ns;
}

static bool token_byte(unsigned char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
           (c >= '0' && c <= '9') || (c && strchr("!#$%&'*+-.^`|~", c));
}

static bool field_value(const char* p, const char* end) {
    for (; p < end; ++p) {
        unsigned char c = (unsigned char)*p;
        if ((c < 32 && c != '\t') || c == 127) return false;
    }
    return true;
}

static bool field_is(const char* name, size_t size, const char* lower) {
    for (size_t i = 0; i < size; ++i) {
        if (!lower[i]) return false;
        unsigned char c = (unsigned char)name[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != (unsigned char)lower[i]) return false;
    }
    return lower[size] == '\0';
}

static bool ows(char c) { return c == ' ' || c == '\t'; }

static const char* field_colon(const char* line, const char* end) {
    const char* colon = memchr(line, ':', (size_t)(end - line));
    if (!colon || colon == line) return NULL;
    size_t name_size = strspn(line, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
                                   "0123456789!#$%&'*+-.^`|~");
    return name_size == (size_t)(colon - line) && field_value(colon + 1, end) ? colon : NULL;
}

static bool end_to_end_trailer(const char* line, size_t n) {
    return !field_is(line, n, "content-length") && !field_is(line, n, "transfer-encoding") &&
           !field_is(line, n, "host") && !field_is(line, n, "connection") &&
           !field_is(line, n, "trailer") && !field_is(line, n, "upgrade");
}

static int hex_value(unsigned char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static const char* quoted_extension(const char* p, const char* end) {
    for (++p; p < end; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c == '"') return p + 1;
        if (c == '\\') {
            if (++p == end) break;
            c = (unsigned char)*p;
        }
        if ((c < 32 && c != '\t') || c == 127) break;
    }
    return NULL;
}

static bool chunk_extensions(const char* p, const char* end) {
    while (p < end) {
        while (p < end && ows(*p)) ++p;
        if (p == end || *p++ != ';') return false;
        while (p < end && ows(*p)) ++p;
        const char* name = p;
        while (p < end && token_byte((unsigned char)*p)) ++p;
        if (p == name) return false;
        const char* equals = p;
        while (equals < end && ows(*equals)) ++equals;
        if (equals == end || *equals != '=') continue;
        p = equals + 1;
        while (p < end && ows(*p)) ++p;
        if (p == end) return false;
        if (*p == '"') {
            p = quoted_extension(p, end);
            if (!p) return false;
        } else {
            const char* value = p;
            while (p < end && token_byte((unsigned char)*p)) ++p;
            if (p == value) return false;
        }
    }
    return true;
}

/* Cursor offsets survive buffer relocation. A fragmented line is scanned
 * only once, and each complete chunk is validated only once. */
typedef struct {
    size_t pos;
    size_t scan;
    size_t length;
    size_t decoded;
    bool payload;
    bool trailers;
} http_chunk_t;

/* Return 1 for a complete body, 0 for missing bytes, or an HTTP error. */
static int scan_chunks(http_chunk_t* chunk, const char* data, size_t used,
                       size_t limit, size_t body_limit, char* output) {
    while (chunk->pos < used) {
        if (chunk->payload) {
            size_t end = chunk->pos + chunk->length;
            if (used < end + 2) return 0;
            if (data[end] != '\r' || data[end + 1] != '\n' ||
                memchr(data + chunk->pos, '\0', chunk->length)) return KEEL_HTTP_MALFORMED;
            if (output) memcpy(output + chunk->decoded, data + chunk->pos, chunk->length);
            chunk->decoded += chunk->length;
            chunk->scan = chunk->pos = end + 2;
            chunk->payload = false;
            continue;
        }

        const char* lf = memchr(data + chunk->scan, '\n', used - chunk->scan);
        if (!lf) {
            chunk->scan = used;
            return used - chunk->pos >= HTTP_HEAD_LIMIT ? KEEL_HTTP_TOO_LARGE : 0;
        }
        const char* line = data + chunk->pos;
        if (lf == line || lf[-1] != '\r') return KEEL_HTTP_MALFORMED;
        if ((size_t)(lf - line) >= HTTP_HEAD_LIMIT) return KEEL_HTTP_TOO_LARGE;
        const char* end = lf - 1;
        chunk->scan = chunk->pos = (size_t)(lf - data) + 1;
        if (chunk->trailers) {
            if (line == end) return 1;
            const char* colon = field_colon(line, end);
            if (!colon || !end_to_end_trailer(line, (size_t)(colon - line))) return KEEL_HTTP_MALFORMED;
            continue;
        }

        const char* p = line;
        size_t length = 0;
        int digit;
        while (p < end && (digit = hex_value((unsigned char)*p)) >= 0) {
            length = length * 16 + (unsigned)digit;
            if (length > body_limit - chunk->decoded) return KEEL_HTTP_TOO_LARGE;
            ++p;
        }
        if (p == line || !chunk_extensions(p, end)) return KEEL_HTTP_MALFORMED;
        if (!length) {
            chunk->trailers = true;
        } else {
            if (limit - chunk->pos < 2 || length > limit - chunk->pos - 2) return KEEL_HTTP_TOO_LARGE;
            chunk->payload = true;
            chunk->length = length;
        }
    }
    return 0;
}

int64_t keel_http_chunk_decode(const char* wire, int64_t bytes, char* out, int64_t capacity) {
    if (!wire || bytes < 0 || capacity < 0 || (!out && capacity)) return KEEL_HTTP_MALFORMED;
    if (bytes > HTTP_WIRE_LIMIT) return KEEL_HTTP_TOO_LARGE;
    if (capacity > HTTP_BODY_LIMIT) capacity = HTTP_BODY_LIMIT;
    http_chunk_t chunk = {0};
    int result = scan_chunks(&chunk, wire, (size_t)bytes, HTTP_WIRE_LIMIT, (size_t)capacity, out);
    if (result < 0) return result;
    if (!result) return KEEL_HTTP_INCOMPLETE;
    return chunk.pos == (size_t)bytes ? (int64_t)chunk.decoded : KEEL_HTTP_MALFORMED;
}

typedef struct {
    size_t line;
    size_t scan;
    size_t end;
    size_t length;
    bool has_length;
    bool has_encoding;
    bool chunked;
    int status;
} http_head_t;

static int scan_head(http_head_t* head, const char* data, size_t used, int32_t response) {
    while (head->scan < used) {
        const char* lf = memchr(data + head->scan, '\n', used - head->scan);
        if (!lf) break;
        const char* line = data + head->line;
        if (lf == line || lf[-1] != '\r') return KEEL_HTTP_MALFORMED;
        const char* end = lf - 1;
        if (!head->line) {
            if (!field_value(line, end)) return KEEL_HTTP_MALFORMED;
            size_t size = (size_t)(end - line);
            if (response) {
                if (size < 13 || memcmp(line, "HTTP/1.1 ", 9) || line[12] != ' ' ||
                    line[9] < '1' || line[9] > '5' || line[10] < '0' || line[10] > '9' ||
                    line[11] < '0' || line[11] > '9') return KEEL_HTTP_MALFORMED;
                head->status = (line[9] - '0') * 100 + (line[10] - '0') * 10 + line[11] - '0';
            } else if (size < 9 || memcmp(end - 9, " HTTP/1.1", 9)) {
                return KEEL_HTTP_MALFORMED;
            }
        } else if (line == end) {
            head->end = (size_t)(lf - data) + 1;
            return head->has_encoding && !head->chunked ? KEEL_HTTP_UNSUPPORTED_ENCODING : 1;
        } else {
            const char* colon = field_colon(line, end);
            if (!colon) return KEEL_HTTP_MALFORMED;
            size_t name_size = (size_t)(colon - line);
            if (name_size == 14 && field_is(line, name_size, "content-length")) {
                if (head->has_length || head->has_encoding) return KEEL_HTTP_MALFORMED;
                head->has_length = true;
                const char* p = colon + 1;
                while (p < end && ows(*p)) ++p;
                if (p == end || *p < '0' || *p > '9') return KEEL_HTTP_MALFORMED;
                /* Saturate here so a later TE field always rejects the conflict. */
                while (p < end && *p >= '0' && *p <= '9') {
                    if (head->length <= HTTP_BODY_LIMIT) head->length = head->length * 10 + (unsigned)(*p - '0');
                    ++p;
                }
                while (p < end && ows(*p)) ++p;
                if (p != end) return KEEL_HTTP_MALFORMED;
            } else if (name_size == 17 && field_is(line, name_size, "transfer-encoding")) {
                if (head->has_encoding || head->has_length) return KEEL_HTTP_MALFORMED;
                head->has_encoding = true;
                const char* p = colon + 1;
                while (p < end && ows(*p)) ++p;
                while (p < end && ows(end[-1])) --end;
                head->chunked = field_is(p, (size_t)(end - p), "chunked");
            }
        }
        head->scan = head->line = (size_t)(lf - data) + 1;
    }
    head->scan = used;
    return 0;
}

static int64_t tls_status(int64_t count) {
    if (count >= 0) return count;
    return count == KEEL_TLS_TIMED_OUT ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
}

/* Only the owner reads. When a deadline is set, retry advisory readiness
 * using nonblocking recv so a spurious wake cannot bypass the deadline. */
static int64_t read_transport(http_wire_t* wire, char* data, size_t size, uint64_t deadline) {
    if (wire->tls) return tls_status(keel_tls_read(wire->tls, data, (int64_t)size, deadline));
    if (!deadline) {
        int64_t n = keel_tcp_recv_bytes(wire->fd, data, (int64_t)size, 0);
        return n >= 0 ? n : KEEL_HTTP_IO_FAILED;
    }
    for (;;) {
        if (keel_monotonic_now_ns() >= deadline) return KEEL_HTTP_TIMED_OUT;
        keel_io_err_t ready = keel_reactor_wait_fd(keel_default_reactor(), (intptr_t)wire->fd,
                                                  KEEL_REACTOR_READ, keel_cancel_current(), deadline);
        if (ready != KEEL_IO_OK) return ready == KEEL_IO_WOULD_BLOCK ? KEEL_HTTP_TIMED_OUT : KEEL_HTTP_IO_FAILED;
#ifdef _WIN32
        int n = recv((SOCKET)wire->fd, data, (int)size, 0);
        if (n >= 0) return n;
        int error = WSAGetLastError();
        if (error != WSAEWOULDBLOCK && error != WSAEINTR) return KEEL_HTTP_IO_FAILED;
#else
        ssize_t n = recv((int)wire->fd, data, size, MSG_DONTWAIT);
        if (n >= 0) return n;
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return KEEL_HTTP_IO_FAILED;
#endif
    }
}

static int64_t fill(http_wire_t* wire, size_t limit, uint64_t deadline) {
    size_t used = wire->end - wire->start;
    if (used >= limit) return KEEL_HTTP_TOO_LARGE;
    if (wire->end == wire->capacity && wire->start) {
        memmove(wire->data, wire->data + wire->start, used);
        wire->start = 0;
        wire->end = used;
    }
    if (wire->end == wire->capacity) {
        size_t capacity = wire->capacity * 2;
        if (capacity > limit) capacity = limit;
        char* data;
        if (wire->data == wire->inline_data) {
            data = malloc(capacity);
            if (data) memcpy(data, wire->data, used);
        } else {
            data = realloc(wire->data, capacity);
        }
        if (!data) return KEEL_HTTP_IO_FAILED;
        wire->data = data;
        wire->capacity = capacity;
    }
    size_t available = wire->capacity - wire->end;
    if (available > limit - used) available = limit - used;
    int64_t n = read_transport(wire, wire->data + wire->end, available, deadline);
    if (n > 0) wire->end += (size_t)n;
    return n;
}

static const char* frame_error(http_wire_t* wire, int64_t error) {
    wire->error = (int32_t)error;
    return NULL;
}

static const char* take(http_wire_t* wire, size_t bytes) {
    char* text = keel_rt_alloc_cstr(bytes);
    if (!text) return frame_error(wire, KEEL_HTTP_IO_FAILED);
    memcpy(text, wire->data + wire->start, bytes);
    text[bytes] = '\0';
    wire->start += bytes;
    if (wire->start == wire->end) wire->start = wire->end = 0;
    return text;
}

const char* keel_http_wire_recv(int64_t handle, int64_t max_bytes, int32_t response) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0) return "";
    if (wire->error) return NULL;
    if (max_bytes <= 0) return frame_error(wire, KEEL_HTTP_TOO_LARGE);
    size_t limit = max_bytes < HTTP_WIRE_LIMIT ? (size_t)max_bytes : HTTP_WIRE_LIMIT;
    size_t head_limit = limit < HTTP_HEAD_LIMIT ? limit : HTTP_HEAD_LIMIT;
    if (wire->start == wire->end) {
        int64_t n = fill(wire, head_limit, deadline_after(wire->idle_ns));
        if (!n) return "";
        if (n < 0) return frame_error(wire, n);
    }
    uint64_t deadline = deadline_after(wire->header_ns);
    http_head_t head = {0};
    for (;;) {
        size_t used = wire->end - wire->start;
        int status = scan_head(&head, wire->data + wire->start, used < head_limit ? used : head_limit, response);
        if (status < 0) return frame_error(wire, status);
        if (status > 0) break;
        int64_t n = fill(wire, head_limit, deadline);
        if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
    }

    if (response && (head.status < 200 || head.status == 204) && (head.has_length || head.has_encoding))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    if (head.status == 205 && (head.length || head.has_encoding))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    if (response == 2 || (response && (head.status < 200 || head.status == 204 || head.status == 205 || head.status == 304)))
        return take(wire, head.end);

    if (head.chunked) {
        http_chunk_t chunk = {.pos = head.end, .scan = head.end};
        for (;;) {
            size_t used = wire->end - wire->start;
            int status = scan_chunks(&chunk, wire->data + wire->start, used < limit ? used : limit,
                                     limit, HTTP_BODY_LIMIT, NULL);
            if (status < 0) return frame_error(wire, status);
            if (status > 0) return take(wire, chunk.pos);
            int64_t n = fill(wire, limit, deadline_after(wire->idle_ns));
            if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
        }
    }

    if (head.length > HTTP_BODY_LIMIT || head.length > limit - head.end)
        return frame_error(wire, KEEL_HTTP_TOO_LARGE);
    size_t total = head.end + head.length;
    while (wire->end - wire->start < total) {
        int64_t n = fill(wire, limit, deadline_after(wire->idle_ns));
        if (n <= 0) return frame_error(wire, n ? n : KEEL_HTTP_INCOMPLETE);
    }
    if (memchr(wire->data + wire->start + head.end, '\0', head.length))
        return frame_error(wire, KEEL_HTTP_MALFORMED);
    return take(wire, total);
}

const char* keel_http_wire_recv_tail(int64_t handle, int64_t max_bytes) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || max_bytes <= 0) return "";
    if (wire->error) return NULL;
    size_t limit = max_bytes < HTTP_BUFFER_SIZE ? (size_t)max_bytes : HTTP_BUFFER_SIZE;
    if (wire->start == wire->end) {
        int64_t n = fill(wire, limit, deadline_after(wire->idle_ns));
        if (!n) return "";
        if (n < 0) return frame_error(wire, n);
    }
    size_t used = wire->end - wire->start;
    if (used > limit) used = limit;
    if (memchr(wire->data + wire->start, '\0', used)) return frame_error(wire, KEEL_HTTP_MALFORMED);
    return take(wire, used);
}

int64_t keel_http_wire_send(int64_t handle, const char* data, int64_t bytes) {
    http_wire_t* wire = wire_handle(handle);
    if (!wire || wire->fd < 0 || !data || bytes < 0 || bytes > HTTP_WIRE_LIMIT) return KEEL_HTTP_IO_FAILED;
    if (memchr(data, '\0', (size_t)bytes)) return KEEL_HTTP_MALFORMED;
    if (!wire->tls) {
        return keel_tcp_send_bytes(wire->fd, data, bytes) == bytes ? bytes : KEEL_HTTP_IO_FAILED;
    }
    uint64_t deadline = deadline_after(wire->idle_ns);
    int64_t sent = 0;
    while (sent < bytes) {
        int64_t n = tls_status(keel_tls_write(wire->tls, data + sent, bytes - sent, deadline));
        if (n <= 0) return n ? n : KEEL_HTTP_IO_FAILED;
        sent += n;
    }
    return sent;
}

int64_t keel_http_chunk_encode(const char* data, int64_t bytes, char* out, int64_t capacity) {
    if (bytes < 0 || capacity < 0 || (!data && bytes) || !out) return KEEL_HTTP_MALFORMED;
    if (bytes > HTTP_BODY_LIMIT) return KEEL_HTTP_TOO_LARGE;
    if (bytes && memchr(data, '\0', (size_t)bytes)) return KEEL_HTTP_MALFORMED;
    char prefix[16];
    int head = snprintf(prefix, sizeof(prefix), "%llx\r\n", (unsigned long long)bytes);
    int64_t total = head + bytes + (bytes ? 7 : 2);
    if (capacity < total) return KEEL_HTTP_TOO_LARGE;
    memcpy(out, prefix, (size_t)head);
    if (bytes) {
        memcpy(out + head, data, (size_t)bytes);
        memcpy(out + head + bytes, "\r\n0\r\n\r\n", 7);
    } else {
        memcpy(out + head, "\r\n", 2);
    }
    return total;
}
