/*
 * Ultra-thin zero-LLVM CLI client (`kova-thin`) for `kova daemon`.
 *
 * Links ONLY system libc/libSystem (or ws2_32 on Windows; zero LLVM/LLD)
 * so startup stays < 1ms instead of paying ~21ms for libLLVM + liblldMachO.
 *
 * Protocol: 4-byte little-endian unsigned length prefix + UTF-8 JSON over
 * AF_UNIX stream socket (matching compiler/daemon_protocol.kova v1).
 */

#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#if !defined(_WIN32) && !defined(_POSIX_C_SOURCE)
#define _POSIX_C_SOURCE 200809L
#endif
#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)
#define _DARWIN_C_SOURCE
#endif

#if defined(_WIN32)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef _CRT_SECURE_NO_WARNINGS
#define _CRT_SECURE_NO_WARNINGS
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <afunix.h>
#ifndef SIO_AF_UNIX_GETPEERPID
#define SIO_AF_UNIX_GETPEERPID _WSAIOR(IOC_VENDOR, 256)
#endif
#include <windows.h>
#include <direct.h>
#include <fcntl.h>
#include <io.h>
#include <process.h>
#include <sys/stat.h>
#ifdef _MSC_VER
#pragma comment(lib, "ws2_32.lib")
#endif
#endif

#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if !defined(_WIN32)
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <CommonCrypto/CommonDigest.h>
#include <crt_externs.h>
#include <mach-o/dyld.h>
#else
extern char **environ;
#endif
typedef int thin_sock_t;
#define THIN_INVALID_SOCK (-1)
#define thin_sock_valid(s) ((s) >= 0)
#define thin_sock_close(s) close(s)
typedef pid_t thin_proc_t;
#define THIN_INVALID_PROC ((pid_t)-1)
#define thin_proc_valid(p) ((p) > 0)
#else
#ifndef STDOUT_FILENO
#define STDOUT_FILENO 1
#endif
#ifndef STDERR_FILENO
#define STDERR_FILENO 2
#endif
#ifndef F_OK
#define F_OK 0
#endif
#ifndef _O_NOINHERIT
#define _O_NOINHERIT 0
#endif
typedef SOCKET thin_sock_t;
#define THIN_INVALID_SOCK INVALID_SOCKET
#define thin_sock_valid(s) ((s) != INVALID_SOCKET)
#define thin_sock_close(s) closesocket(s)
typedef HANDLE thin_proc_t;
#define THIN_INVALID_PROC NULL
#define thin_proc_valid(p) ((p) != NULL)
#endif

#define KOVA_DAEMON_PROTOCOL_VERSION 1
#define KOVA_DAEMON_MAX_FRAME_BYTES (64u * 1024u * 1024u)
/* Maximum JSON container nesting depth, counting the root object as depth 1. */
#define KOVA_JSON_MAX_DEPTH 64u
#define KOVA_DAEMON_DEFAULT_IDLE_SECS 600LL
#define KOVA_DAEMON_CONNECT_MS 200
#define KOVA_DAEMON_SPAWN_WAIT_MS 2500
#define KOVA_DAEMON_IO_MS 300000

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

/* -------------------------------------------------------------------------- */
/* Dynamic byte buffer                                                        */
/* -------------------------------------------------------------------------- */

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} ThinBuf;

static void buf_init(ThinBuf *b) {
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static void buf_free(ThinBuf *b) {
    free(b->data);
    b->data = NULL;
    b->len = 0;
    b->cap = 0;
}

static bool buf_reserve(ThinBuf *b, size_t extra) {
    if (extra > SIZE_MAX - b->len - 1) return false;
    size_t need = b->len + extra + 1;
    if (need <= b->cap) return true;
    size_t next = b->cap ? b->cap : 256;
    while (next < need) {
        if (next > SIZE_MAX / 2) {
            next = need;
            break;
        }
        next *= 2;
    }
    char *p = (char *)realloc(b->data, next);
    if (!p) return false;
    b->data = p;
    b->cap = next;
    return true;
}

static bool buf_append_mem(ThinBuf *b, const void *src, size_t n) {
    if (!buf_reserve(b, n)) return false;
    if (n > 0) memcpy(b->data + b->len, src, n);
    b->len += n;
    b->data[b->len] = '\0';
    return true;
}

static bool buf_append_cstr(ThinBuf *b, const char *s) {
    return buf_append_mem(b, s, strlen(s));
}

static bool buf_append_char(ThinBuf *b, char c) {
    return buf_append_mem(b, &c, 1);
}

static bool buf_append_i64(ThinBuf *b, int64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%lld", (long long)v);
    if (n < 0 || (size_t)n >= sizeof(tmp)) return false;
    return buf_append_mem(b, tmp, (size_t)n);
}

static bool buf_append_json_str(ThinBuf *b, const char *s, size_t n) {
    static const char hex[] = "0123456789abcdef";
    if (!buf_append_char(b, '"')) return false;
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = (unsigned char)s[i];
        switch (c) {
            case '"':  if (!buf_append_cstr(b, "\\\"")) return false; break;
            case '\\': if (!buf_append_cstr(b, "\\\\")) return false; break;
            case '\b': if (!buf_append_cstr(b, "\\b")) return false; break;
            case '\f': if (!buf_append_cstr(b, "\\f")) return false; break;
            case '\n': if (!buf_append_cstr(b, "\\n")) return false; break;
            case '\r': if (!buf_append_cstr(b, "\\r")) return false; break;
            case '\t': if (!buf_append_cstr(b, "\\t")) return false; break;
            default:
                if (c < 0x20) {
                    char esc[7] = { '\\', 'u', '0', '0', hex[c >> 4], hex[c & 0xf], '\0' };
                    if (!buf_append_mem(b, esc, 6)) return false;
                } else {
                    if (!buf_append_char(b, (char)c)) return false;
                }
                break;
        }
    }
    return buf_append_char(b, '"');
}

static bool buf_append_json_cstr(ThinBuf *b, const char *s) {
    return buf_append_json_str(b, s ? s : "", s ? strlen(s) : 0);
}

/* -------------------------------------------------------------------------- */
/* Time & IO helpers                                                          */
/* -------------------------------------------------------------------------- */

static int64_t now_ms(void) {
#if defined(_WIN32)
    return (int64_t)GetTickCount64();
#else
    struct timespec ts;
#if defined(CLOCK_MONOTONIC)
    clock_gettime(CLOCK_MONOTONIC, &ts);
#else
    clock_gettime(CLOCK_REALTIME, &ts);
#endif
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000LL);
#endif
}

static void sleep_ms(int64_t ms) {
    if (ms <= 0) return;
#if defined(_WIN32)
    Sleep((DWORD)(ms > 0x7fffffffLL ? 0x7fffffffLL : ms));
#else
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000);
    ts.tv_nsec = (long)((ms % 1000) * 1000000L);
    while (nanosleep(&ts, &ts) < 0 && errno == EINTR) {}
#endif
}

static bool write_all_fd(int fd, const char *data, size_t len) {
    size_t off = 0;
    while (off < len) {
#if defined(_WIN32)
        size_t rem = len - off;
        unsigned int chunk = rem > 0x40000000u ? 0x40000000u : (unsigned int)rem;
        int n = _write(fd, data + off, chunk);
#else
        ssize_t n = write(fd, data + off, len - off);
#endif
        if (n < 0) {
            if (errno == EINTR) continue;
            return false;
        }
        if (n == 0) return false;
        off += (size_t)n;
    }
    return true;
}

/* -------------------------------------------------------------------------- */
/* SHA-256 (CommonCrypto on macOS, portable C99 elsewhere)                    */
/* -------------------------------------------------------------------------- */

#if !defined(__APPLE__)
typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t data[64];
    size_t datalen;
} ThinSha256;

static uint32_t sha_rotr(uint32_t x, uint32_t n) {
    return (x >> n) | (x << (32 - n));
}

static void sha256_transform(ThinSha256 *ctx, const uint8_t data[64]) {
    static const uint32_t k[64] = {
        0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
        0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
        0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu, 0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
        0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
        0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
        0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
        0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
        0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u, 0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u
    };
    uint32_t m[64];
    for (int i = 0, j = 0; i < 16; ++i, j += 4) {
        m[i] = ((uint32_t)data[j] << 24) | ((uint32_t)data[j + 1] << 16) |
               ((uint32_t)data[j + 2] << 8) | ((uint32_t)data[j + 3]);
    }
    for (int i = 16; i < 64; ++i) {
        uint32_t s0 = sha_rotr(m[i - 15], 7) ^ sha_rotr(m[i - 15], 18) ^ (m[i - 15] >> 3);
        uint32_t s1 = sha_rotr(m[i - 2], 17) ^ sha_rotr(m[i - 2], 19) ^ (m[i - 2] >> 10);
        m[i] = m[i - 16] + s0 + m[i - 7] + s1;
    }
    uint32_t a = ctx->state[0], b = ctx->state[1], c = ctx->state[2], d = ctx->state[3];
    uint32_t e = ctx->state[4], f = ctx->state[5], g = ctx->state[6], h = ctx->state[7];
    for (int i = 0; i < 64; ++i) {
        uint32_t S1 = sha_rotr(e, 6) ^ sha_rotr(e, 11) ^ sha_rotr(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t temp1 = h + S1 + ch + k[i] + m[i];
        uint32_t S0 = sha_rotr(a, 2) ^ sha_rotr(a, 13) ^ sha_rotr(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t temp2 = S0 + maj;
        h = g; g = f; f = e; e = d + temp1;
        d = c; c = b; b = a; a = temp1 + temp2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += d;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
}

static void thin_sha256_init(ThinSha256 *ctx) {
    ctx->datalen = 0;
    ctx->bitlen = 0;
    ctx->state[0] = 0x6a09e667u; ctx->state[1] = 0xbb67ae85u;
    ctx->state[2] = 0x3c6ef372u; ctx->state[3] = 0xa54ff53au;
    ctx->state[4] = 0x510e527fu; ctx->state[5] = 0x9b05688cu;
    ctx->state[6] = 0x1f83d9abu; ctx->state[7] = 0x5be0cd19u;
}

static void thin_sha256_update(ThinSha256 *ctx, const uint8_t *data, size_t len) {
    for (size_t i = 0; i < len; ++i) {
        ctx->data[ctx->datalen++] = data[i];
        if (ctx->datalen == 64) {
            sha256_transform(ctx, ctx->data);
            ctx->bitlen += 512;
            ctx->datalen = 0;
        }
    }
}

static void thin_sha256_final(ThinSha256 *ctx, uint8_t hash[32]) {
    size_t i = ctx->datalen;
    if (ctx->datalen < 56) {
        ctx->data[i++] = 0x80;
        while (i < 56) ctx->data[i++] = 0x00;
    } else {
        ctx->data[i++] = 0x80;
        while (i < 64) ctx->data[i++] = 0x00;
        sha256_transform(ctx, ctx->data);
        memset(ctx->data, 0, 56);
    }
    ctx->bitlen += ctx->datalen * 8;
    for (int j = 0; j < 8; ++j) {
        ctx->data[63 - j] = (uint8_t)((ctx->bitlen >> (j * 8)) & 0xffu);
    }
    sha256_transform(ctx, ctx->data);
    for (int j = 0; j < 8; ++j) {
        hash[j * 4 + 0] = (uint8_t)((ctx->state[j] >> 24) & 0xffu);
        hash[j * 4 + 1] = (uint8_t)((ctx->state[j] >> 16) & 0xffu);
        hash[j * 4 + 2] = (uint8_t)((ctx->state[j] >> 8) & 0xffu);
        hash[j * 4 + 3] = (uint8_t)(ctx->state[j] & 0xffu);
    }
}
#endif

static void sha256_bytes_hex(const void *data, size_t len, char out_hex[65]) {
    static const char hex[] = "0123456789abcdef";
    uint8_t digest[32];
#if defined(__APPLE__)
    CC_SHA256(data, (CC_LONG)len, digest);
#else
    ThinSha256 ctx;
    thin_sha256_init(&ctx);
    thin_sha256_update(&ctx, (const uint8_t *)data, len);
    thin_sha256_final(&ctx, digest);
#endif
    for (size_t i = 0; i < 32; ++i) {
        out_hex[i * 2] = hex[digest[i] >> 4];
        out_hex[i * 2 + 1] = hex[digest[i] & 0x0f];
    }
    out_hex[64] = '\0';
}

static bool sha256_file_hex(const char *path, char out_hex[65]) {
#if defined(_WIN32)
    int fd = _open(path, _O_RDONLY | _O_BINARY | _O_NOINHERIT);
#else
    int fd = open(path, O_RDONLY | O_CLOEXEC);
#endif
    if (fd < 0) return false;
    uint8_t *buf = (uint8_t *)malloc(65536);
    if (!buf) {
#if defined(_WIN32)
        _close(fd);
#else
        close(fd);
#endif
        return false;
    }
#if defined(__APPLE__)
    CC_SHA256_CTX ctx;
    CC_SHA256_Init(&ctx);
#else
    ThinSha256 ctx;
    thin_sha256_init(&ctx);
#endif
    bool ok = true;
    for (;;) {
#if defined(_WIN32)
        int n = _read(fd, buf, 65536u);
#else
        ssize_t n = read(fd, buf, 65536);
#endif
        if (n < 0) {
            if (errno == EINTR) continue;
            ok = false;
            break;
        }
        if (n == 0) break;
#if defined(__APPLE__)
        CC_SHA256_Update(&ctx, buf, (CC_LONG)n);
#else
        thin_sha256_update(&ctx, buf, (size_t)n);
#endif
    }
    free(buf);
#if defined(_WIN32)
    _close(fd);
#else
    close(fd);
#endif
    if (!ok) return false;
    uint8_t digest[32];
#if defined(__APPLE__)
    CC_SHA256_Final(digest, &ctx);
#else
    thin_sha256_final(&ctx, digest);
#endif
    static const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < 32; ++i) {
        out_hex[i * 2] = hex[digest[i] >> 4];
        out_hex[i * 2 + 1] = hex[digest[i] & 0x0f];
    }
    out_hex[64] = '\0';
    return true;
}

/* -------------------------------------------------------------------------- */
/* Executable resolution, sidecar digest, and socket path calculation         */
/* -------------------------------------------------------------------------- */

static bool thin_is_sep(char c) {
#if defined(_WIN32)
    return c == '/' || c == '\\';
#else
    return c == '/';
#endif
}

static bool thin_has_sep(const char *p) {
    if (!p) return false;
    for (; *p; ++p) {
        if (thin_is_sep(*p)) return true;
    }
    return false;
}

static const char *thin_last_sep(const char *p) {
    if (!p) return NULL;
    const char *last = NULL;
    for (; *p; ++p) {
        if (thin_is_sep(*p)) last = p;
    }
    return last;
}

#if !defined(_WIN32)
static bool thin_is_abs(const char *p) {
    if (!p || !*p) return false;
    return p[0] == '/';
}
#endif

#if defined(_WIN32)
typedef struct {
    bool valid;
    DWORD volume;
    DWORD idx_hi;
    DWORD idx_lo;
} ThinFileId;

static bool is_regular_executable(const char *path, ThinFileId *id_out) {
    WIN32_FILE_ATTRIBUTE_DATA fa;
    if (!GetFileAttributesExA(path, GetFileExInfoStandard, &fa)) return false;
    if (fa.dwFileAttributes == INVALID_FILE_ATTRIBUTES ||
        (fa.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
        return false;
    }
    if (id_out) {
        id_out->valid = false;
        HANDLE h = CreateFileA(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                               NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
        if (h != INVALID_HANDLE_VALUE) {
            BY_HANDLE_FILE_INFORMATION info;
            if (GetFileInformationByHandle(h, &info)) {
                id_out->valid = true;
                id_out->volume = info.dwVolumeSerialNumber;
                id_out->idx_hi = info.nFileIndexHigh;
                id_out->idx_lo = info.nFileIndexLow;
            }
            CloseHandle(h);
        }
    }
    return true;
}

static bool same_file_id(const ThinFileId *a, const ThinFileId *b) {
    return a->valid && b->valid &&
           a->volume == b->volume && a->idx_hi == b->idx_hi && a->idx_lo == b->idx_lo;
}

static bool win_resolve_path(const char *path, char *out, size_t cap) {
    char resolved[PATH_MAX];
    if (_fullpath(resolved, path, sizeof(resolved)) && strlen(resolved) < cap) {
        snprintf(out, cap, "%s", resolved);
        return true;
    }
    if (strlen(path) < cap) {
        snprintf(out, cap, "%s", path);
        return true;
    }
    return false;
}

static bool win_ends_with_exe(const char *name) {
    size_t n = strlen(name);
    if (n < 4) return false;
    return _stricmp(name + n - 4, ".exe") == 0;
}

static bool win_check_exe_cand(const char *cand, const ThinFileId *self_id, bool have_self_id,
                               char *out, size_t cap) {
    ThinFileId id;
    if (is_regular_executable(cand, &id) && (!have_self_id || !same_file_id(&id, self_id))) {
        return win_resolve_path(cand, out, cap);
    }
    if (!win_ends_with_exe(cand)) {
        char with_exe[PATH_MAX];
        int n = snprintf(with_exe, sizeof(with_exe), "%s.exe", cand);
        if (n > 0 && (size_t)n < sizeof(with_exe) &&
            is_regular_executable(with_exe, &id) && (!have_self_id || !same_file_id(&id, self_id))) {
            return win_resolve_path(with_exe, out, cap);
        }
    }
    return false;
}
#else
typedef struct stat ThinFileId;

static bool is_regular_executable(const char *path, ThinFileId *st_out) {
    struct stat st;
    if (stat(path, &st) != 0) return false;
    if (!S_ISREG(st.st_mode)) return false;
    if (access(path, X_OK) != 0) return false;
    if (st_out) *st_out = st;
    return true;
}

static bool same_file_id(const ThinFileId *a, const ThinFileId *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}
#endif

static void get_self_exe(const char *argv0, char *out, size_t cap) {
    out[0] = '\0';
#if defined(_WIN32)
    char raw[PATH_MAX];
    DWORD n = GetModuleFileNameA(NULL, raw, (DWORD)sizeof(raw));
    if (n > 0 && n < (DWORD)sizeof(raw)) {
        if (win_resolve_path(raw, out, cap)) return;
    }
    if (argv0 && *argv0) (void)win_resolve_path(argv0, out, cap);
#elif defined(__APPLE__)
    char raw[PATH_MAX];
    uint32_t sz = (uint32_t)sizeof(raw);
    if (_NSGetExecutablePath(raw, &sz) == 0) {
        char resolved[PATH_MAX];
        if (realpath(raw, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
            return;
        }
        if (strlen(raw) < cap) {
            snprintf(out, cap, "%s", raw);
            return;
        }
    }
    if (argv0 && *argv0) {
        char resolved[PATH_MAX];
        if (realpath(argv0, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
        } else {
            snprintf(out, cap, "%s", argv0);
        }
    }
#elif defined(__linux__)
    char raw[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", raw, sizeof(raw) - 1);
    if (n > 0) {
        raw[n] = '\0';
        char resolved[PATH_MAX];
        if (realpath(raw, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
            return;
        }
        if ((size_t)n < cap) {
            snprintf(out, cap, "%s", raw);
            return;
        }
    }
    if (argv0 && *argv0) {
        char resolved[PATH_MAX];
        if (realpath(argv0, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
        } else {
            snprintf(out, cap, "%s", argv0);
        }
    }
#else
    if (argv0 && *argv0) {
        char resolved[PATH_MAX];
        if (realpath(argv0, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
        } else {
            snprintf(out, cap, "%s", argv0);
        }
    }
#endif
}

static bool search_path_for(const char *name, const ThinFileId *self_id, bool have_self_id,
                            char *out, size_t cap) {
    const char *path_env = getenv("PATH");
    if (!path_env || !*path_env) return false;
#if defined(_WIN32)
    const char sep = ';';
    const char path_sep = '\\';
#else
    const char sep = ':';
    const char path_sep = '/';
#endif
    const char *p = path_env;
    while (*p) {
        const char *delim = strchr(p, sep);
        size_t dlen = delim ? (size_t)(delim - p) : strlen(p);
        char cand[PATH_MAX];
        if (dlen >= sizeof(cand)) {
            if (!delim) break;
            p = delim + 1;
            continue;
        }
        int n;
        if (dlen == 0) {
            n = snprintf(cand, sizeof(cand), ".%c%s", path_sep, name);
        } else {
            n = snprintf(cand, sizeof(cand), "%.*s%c%s", (int)dlen, p, path_sep, name);
        }
        if (n <= 0 || (size_t)n >= sizeof(cand)) {
            if (!delim) break;
            p = delim + 1;
            continue;
        }
#if defined(_WIN32)
        if (win_check_exe_cand(cand, self_id, have_self_id, out, cap)) return true;
#else
        ThinFileId st;
        if (is_regular_executable(cand, &st) &&
            (!have_self_id || !same_file_id(&st, self_id))) {
            char resolved[PATH_MAX];
            if (realpath(cand, resolved) && strlen(resolved) < cap) {
                snprintf(out, cap, "%s", resolved);
                return true;
            }
            if (strlen(cand) < cap) {
                snprintf(out, cap, "%s", cand);
                return true;
            }
        }
#endif
        if (!delim) break;
        p = delim + 1;
    }
    return false;
}

static bool check_sibling_in_dir(const char *path_in_dir, const char *name,
                                 const ThinFileId *self_id, bool have_self_id,
                                 char *out, size_t cap) {
    if (!path_in_dir || !*path_in_dir) return false;
    const char *slash = thin_last_sep(path_in_dir);
    if (!slash) return false;
    size_t dlen = (size_t)(slash - path_in_dir);
    char cand[PATH_MAX];
    if (dlen >= sizeof(cand)) return false;
    int n;
    if (dlen == 0) {
        n = snprintf(cand, sizeof(cand), "/%s", name);
    } else {
        n = snprintf(cand, sizeof(cand), "%.*s/%s", (int)dlen, path_in_dir, name);
    }
    if (n <= 0 || (size_t)n >= sizeof(cand)) return false;
#if defined(_WIN32)
    return win_check_exe_cand(cand, self_id, have_self_id, out, cap);
#else
    ThinFileId st;
    if (is_regular_executable(cand, &st) &&
        (!have_self_id || !same_file_id(&st, self_id))) {
        char resolved[PATH_MAX];
        if (realpath(cand, resolved) && strlen(resolved) < cap) {
            snprintf(out, cap, "%s", resolved);
            return true;
        }
        if (strlen(cand) < cap) {
            snprintf(out, cap, "%s", cand);
            return true;
        }
    }
    return false;
#endif
}

static bool resolve_core_binary(const char *argv0, char *out, size_t cap) {
    char self_exe[PATH_MAX];
    get_self_exe(argv0, self_exe, sizeof(self_exe));
    ThinFileId self_id;
    bool have_self_id = (self_exe[0] != '\0' && is_regular_executable(self_exe, &self_id));

    const char *env_bin = getenv("KOVA_CORE_BIN");
    if (env_bin && *env_bin) {
        if (thin_has_sep(env_bin)) {
#if defined(_WIN32)
            return win_check_exe_cand(env_bin, &self_id, have_self_id, out, cap);
#else
            ThinFileId st;
            if (is_regular_executable(env_bin, &st) &&
                (!have_self_id || !same_file_id(&st, &self_id))) {
                char resolved[PATH_MAX];
                if (realpath(env_bin, resolved) && strlen(resolved) < cap) {
                    snprintf(out, cap, "%s", resolved);
                } else {
                    snprintf(out, cap, "%s", env_bin);
                }
                return true;
            }
            return false;
#endif
        }
        if (search_path_for(env_bin, &self_id, have_self_id, out, cap)) return true;
        return false;
    }

#if defined(_WIN32)
    static const char *const names[2] = { "kova-core.exe", "kova.exe" };
#else
    static const char *const names[2] = { "kova-core", "kova" };
#endif
    for (int i = 0; i < 2; ++i) {
        if (check_sibling_in_dir(self_exe, names[i], &self_id, have_self_id, out, cap)) return true;
        if (argv0 && check_sibling_in_dir(argv0, names[i], &self_id, have_self_id, out, cap)) return true;
    }
    for (int i = 0; i < 2; ++i) {
        if (search_path_for(names[i], &self_id, have_self_id, out, cap)) return true;
    }
    return false;
}

static bool file_stamp_parts(const char *path, int64_t *size_out, int64_t *msec_out, int64_t *mnsec_out) {
#if defined(_WIN32)
    WIN32_FILE_ATTRIBUTE_DATA fad;
    if (!GetFileAttributesExA(path, GetFileExInfoStandard, &fad)) return false;
    if (fad.dwFileAttributes == INVALID_FILE_ATTRIBUTES ||
        (fad.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
        return false;
    }
    *size_out = (int64_t)(((uint64_t)fad.nFileSizeHigh << 32) | (uint64_t)fad.nFileSizeLow);
    uint64_t ft = ((uint64_t)fad.ftLastWriteTime.dwHighDateTime << 32) |
                  (uint64_t)fad.ftLastWriteTime.dwLowDateTime;
    *msec_out = (int64_t)(ft / UINT64_C(10000000));
    *mnsec_out = (int64_t)((ft % UINT64_C(10000000)) * UINT64_C(100));
    return true;
#else
    struct stat st;
    if (stat(path, &st) != 0) return false;
    *size_out = (int64_t)st.st_size;
#if defined(__APPLE__)
    *msec_out = (int64_t)st.st_mtimespec.tv_sec;
    *mnsec_out = (int64_t)st.st_mtimespec.tv_nsec;
#else
    *msec_out = (int64_t)st.st_mtim.tv_sec;
    *mnsec_out = (int64_t)st.st_mtim.tv_nsec;
#endif
    return true;
#endif
}

static bool is_valid_hex64(const char *s) {
    if (!s) return false;
    for (int i = 0; i < 64; ++i) {
        char c = s[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
    }
    return s[64] == '\0';
}

static bool read_sidecar_digest(const char *sidecar_path, int64_t size, int64_t msec, int64_t mnsec,
                                char out_hex[65]) {
#if defined(_WIN32)
    int fd = _open(sidecar_path, _O_RDONLY | _O_BINARY | _O_NOINHERIT);
#else
    int fd = open(sidecar_path, O_RDONLY | O_CLOEXEC);
#endif
    if (fd < 0) return false;
    char buf[256];
#if defined(_WIN32)
    int n = _read(fd, buf, (unsigned int)(sizeof(buf) - 1));
    _close(fd);
#else
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
#endif
    if (n <= 0) return false;
    buf[n] = '\0';

    long long fsize = 0, fmsec = 0, fmnsec = 0;
    char fhex[65] = {0};
    if (sscanf(buf, "v1 %lld %lld %lld %64s", &fsize, &fmsec, &fmnsec, fhex) != 4) return false;
    if ((int64_t)fsize != size || (int64_t)fmsec != msec || (int64_t)fmnsec != mnsec) return false;
    if (!is_valid_hex64(fhex)) return false;
    memcpy(out_hex, fhex, 65);
    return true;
}

static void write_sidecar_digest(const char *sidecar_path, int64_t size, int64_t msec, int64_t mnsec,
                                 const char hex[65]) {
    char tmp[PATH_MAX];
#if defined(_WIN32)
    long pid_num = (long)_getpid();
#else
    long pid_num = (long)getpid();
#endif
    int n = snprintf(tmp, sizeof(tmp), "%s.tmp.%ld", sidecar_path, pid_num);
    if (n < 0 || (size_t)n >= sizeof(tmp)) return;
#if defined(_WIN32)
    int fd = _open(tmp, _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY | _O_NOINHERIT, _S_IREAD | _S_IWRITE);
#else
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
#endif
    if (fd < 0) return;
    char line[256];
    int ln = snprintf(line, sizeof(line), "v1 %lld %lld %lld %s\n",
                      (long long)size, (long long)msec, (long long)mnsec, hex);
    bool ok = (ln > 0 && (size_t)ln < sizeof(line) && write_all_fd(fd, line, (size_t)ln));
#if defined(_WIN32)
    _close(fd);
    if (ok) {
        if (!MoveFileExA(tmp, sidecar_path, MOVEFILE_REPLACE_EXISTING)) (void)_unlink(tmp);
    } else {
        (void)_unlink(tmp);
    }
#else
    close(fd);
    if (ok) {
        if (rename(tmp, sidecar_path) != 0) (void)unlink(tmp);
    } else {
        (void)unlink(tmp);
    }
#endif
}

/* Canonicalize cache root matching compiler/build_cas.kova:build_cache_root_path */
static void canonicalize_cache_root(const char *raw, char *out, size_t cap) {
    out[0] = '\0';
    if (!raw || !*raw) return;

#if defined(_WIN32)
    char abs_buf[PATH_MAX];
    if (_fullpath(abs_buf, raw, sizeof(abs_buf))) {
        for (char *p = abs_buf; *p; ++p) {
            if (*p == '\\') *p = '/';
        }
        size_t len = strlen(abs_buf);
        while (len > 3 && abs_buf[len - 1] == '/') len--;
        abs_buf[len] = '\0';
        snprintf(out, cap, "%s", abs_buf);
    } else {
        snprintf(out, cap, "%s", raw);
    }
#else
    char abs_buf[PATH_MAX];
    if (thin_is_abs(raw)) {
        snprintf(abs_buf, sizeof(abs_buf), "%s", raw);
    } else {
        char cwd[PATH_MAX];
        if (!getcwd(cwd, sizeof(cwd))) return;
        snprintf(abs_buf, sizeof(abs_buf), "%s/%s", cwd, raw);
    }

    size_t len = strlen(abs_buf);
    while (len > 1) {
        if (abs_buf[len - 1] == '/') {
            len--;
        } else if (len >= 2 && abs_buf[len - 1] == '.' && abs_buf[len - 2] == '/') {
            len--;
        } else {
            break;
        }
    }
    abs_buf[len] = '\0';

    /* Walk backwards until realpath succeeds on an existing ancestor directory. */
    char probe[PATH_MAX];
    snprintf(probe, sizeof(probe), "%s", abs_buf);
    size_t split = len;
    char resolved_prefix[PATH_MAX] = {0};
    for (;;) {
        if (realpath(probe, resolved_prefix)) break;
        if (split <= 1) {
            snprintf(out, cap, "%s", abs_buf);
            return;
        }
        while (split > 1 && probe[split - 1] != '/') split--;
        if (split <= 1) {
            probe[0] = '/';
            probe[1] = '\0';
            split = 1;
        } else {
            probe[split - 1] = '\0';
            split--;
        }
    }

    if (split == len) {
        snprintf(out, cap, "%s", resolved_prefix);
    } else {
        const char *tail = abs_buf + split;
        while (*tail == '/') tail++;
        if (strcmp(resolved_prefix, "/") == 0) {
            snprintf(out, cap, "/%s", tail);
        } else {
            snprintf(out, cap, "%s/%s", resolved_prefix, tail);
        }
    }
#endif
}

static void resolve_cache_root(char *out, size_t cap) {
    out[0] = '\0';
    static const char *const vars[4] = { "KOVA_CACHE_DIR", "KOVA_GLOBAL_CACHE_DIR", "KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR" };
    for (int i = 0; i < 4; ++i) {
        const char *v = getenv(vars[i]);
        if (v && *v) {
            canonicalize_cache_root(v, out, cap);
            return;
        }
    }
    const char *home = getenv("HOME");
#if defined(_WIN32)
    if (!home || !*home) home = getenv("USERPROFILE");
#endif
    if (home && *home) {
        char cand[PATH_MAX];
        snprintf(cand, sizeof(cand), "%s/.cache/kova", home);
        canonicalize_cache_root(cand, out, cap);
        return;
    }
    const char *tmp = getenv("TMPDIR");
#if defined(_WIN32)
    if (!tmp || !*tmp) tmp = getenv("TMP");
    if (!tmp || !*tmp) tmp = getenv("TEMP");
    const char *base = (tmp && *tmp) ? tmp : ".";
#else
    const char *base = (tmp && *tmp) ? tmp : "/tmp";
#endif
    char cand[PATH_MAX];
    snprintf(cand, sizeof(cand), "%s/kova-cache", base);
    canonicalize_cache_root(cand, out, cap);
}

static bool compute_compiler_digest(const char *core_bin, const char *cache_root, char out_hex[65]) {
    int64_t size = 0, msec = 0, mnsec = 0;
    if (!file_stamp_parts(core_bin, &size, &msec, &mnsec)) return false;

    char sidecar[PATH_MAX];
    int sidecar_n = snprintf(sidecar, sizeof(sidecar), "%s.digest", core_bin);
    bool have_sidecar = sidecar_n > 0 && (size_t)sidecar_n < sizeof(sidecar);
    if (have_sidecar && read_sidecar_digest(sidecar, size, msec, mnsec, out_hex)) {
        return true;
    }

    char dir[PATH_MAX] = {0};
    char fallback_sidecar[PATH_MAX] = {0};
    bool have_fallback = false;
    if (cache_root && *cache_root) {
        char path_hash[65];
        sha256_bytes_hex(core_bin, strlen(core_bin), path_hash);
        int dir_n = snprintf(dir, sizeof(dir), "%s/daemon", cache_root);
        if (dir_n > 0 && (size_t)dir_n < sizeof(dir)) {
            int fb_n = snprintf(fallback_sidecar, sizeof(fallback_sidecar),
                                "%s/thin-%.16s.digest", dir, path_hash);
            if (fb_n > 0 && (size_t)fb_n < sizeof(fallback_sidecar)) {
                have_fallback = true;
                if (read_sidecar_digest(fallback_sidecar, size, msec, mnsec, out_hex)) {
                    return true;
                }
            }
        }
    }

    if (!sha256_file_hex(core_bin, out_hex)) return false;

    if (have_sidecar) {
        write_sidecar_digest(sidecar, size, msec, mnsec, out_hex);
    }
    if (have_fallback) {
#if defined(_WIN32)
        (void)_mkdir(cache_root);
        (void)_mkdir(dir);
#else
        (void)mkdir(cache_root, 0700);
        (void)mkdir(dir, 0700);
#endif
        write_sidecar_digest(fallback_sidecar, size, msec, mnsec, out_hex);
    }
    return true;
}

static void resolve_socket_path(const char *explicit_sock, const char *cache_root,
                                const char *compiler_digest, char *out, size_t cap) {
    if (explicit_sock && *explicit_sock) {
        snprintf(out, cap, "%s", explicit_sock);
        return;
    }
    const char *env_sock = getenv("KOVA_DAEMON_SOCK");
    if (env_sock && *env_sock) {
        snprintf(out, cap, "%s", env_sock);
        return;
    }
    char short_digest[17];
    if (compiler_digest && strlen(compiler_digest) >= 16) {
        memcpy(short_digest, compiler_digest, 16);
        short_digest[16] = '\0';
    } else if (compiler_digest && *compiler_digest) {
        snprintf(short_digest, sizeof(short_digest), "%s", compiler_digest);
    } else {
        snprintf(short_digest, sizeof(short_digest), "unknown");
    }

    if (cache_root && *cache_root) {
        char cand[PATH_MAX];
        int n = snprintf(cand, sizeof(cand), "%s/daemon/kova-%s.sock", cache_root, short_digest);
        if (n > 0 && n < 100 && (size_t)n < cap) {
            snprintf(out, cap, "%s", cand);
            return;
        }
        ThinBuf material;
        buf_init(&material);
        buf_append_cstr(&material, cache_root);
        buf_append_char(&material, '\n');
        buf_append_cstr(&material, short_digest);
        char hex[65];
        sha256_bytes_hex(material.data ? material.data : "", material.len, hex);
        buf_free(&material);
#if defined(_WIN32)
        char tmp_dir[MAX_PATH + 1];
        DWORD tlen = GetTempPathA(MAX_PATH, tmp_dir);
        if (tlen > 0 && tlen <= MAX_PATH) {
            while (tlen > 0 && (tmp_dir[tlen - 1] == '\\' || tmp_dir[tlen - 1] == '/')) {
                tmp_dir[--tlen] = '\0';
            }
            int tn = snprintf(out, cap, "%s/kova-d-%.12s.sock", tmp_dir, hex);
            if (tn > 0 && tn < 100 && (size_t)tn < cap) return;
        }
        snprintf(out, cap, "kova-d-%.12s.sock", hex);
#else
        snprintf(out, cap, "/tmp/kova-d-%lu-%.12s.sock", (unsigned long)geteuid(), hex);
#endif
        return;
    }
#if defined(_WIN32)
    snprintf(out, cap, "kova-d-%s.sock", short_digest);
#else
    snprintf(out, cap, "/tmp/kova-d-%lu-%s.sock", (unsigned long)geteuid(), short_digest);
#endif
}

/* -------------------------------------------------------------------------- */
/* AF_UNIX nonblocking framed IPC                                             */
/* -------------------------------------------------------------------------- */

#if defined(_WIN32)
static bool ensure_winsock(void) {
    static bool initialized = false;
    static bool ok = false;
    if (!initialized) {
        WSADATA wsa;
        ok = (WSAStartup(MAKEWORD(2, 2), &wsa) == 0);
        initialized = true;
    }
    return ok;
}

static bool win_read_token_user(HANDLE token,
                                BOOL (WINAPI *get_tok_info)(HANDLE, TOKEN_INFORMATION_CLASS, LPVOID, DWORD, PDWORD),
                                PTOKEN_USER *user_out) {
    *user_out = NULL;
    DWORD needed = 0;
    if (get_tok_info(token, TokenUser, NULL, 0, &needed) ||
        GetLastError() != ERROR_INSUFFICIENT_BUFFER || needed == 0) {
        return false;
    }
    PTOKEN_USER info = (PTOKEN_USER)malloc(needed);
    if (!info) return false;
    if (!get_tok_info(token, TokenUser, info, needed, &needed)) {
        free(info);
        return false;
    }
    *user_out = info;
    return true;
}

static bool win_same_user_pid(DWORD peer_pid) {
    typedef BOOL (WINAPI *open_tok_fn)(HANDLE, DWORD, PHANDLE);
    typedef BOOL (WINAPI *get_tok_fn)(HANDLE, TOKEN_INFORMATION_CLASS, LPVOID, DWORD, PDWORD);
    typedef BOOL (WINAPI *eq_sid_fn)(PSID, PSID);

    static bool loaded = false;
    static open_tok_fn p_open_tok = NULL;
    static get_tok_fn p_get_tok = NULL;
    static eq_sid_fn p_eq_sid = NULL;
    if (!loaded) {
        HMODULE advapi = LoadLibraryExW(L"advapi32.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (advapi) {
            FARPROC f1 = GetProcAddress(advapi, "OpenProcessToken");
            FARPROC f2 = GetProcAddress(advapi, "GetTokenInformation");
            FARPROC f3 = GetProcAddress(advapi, "EqualSid");
            if (f1 && f2 && f3) {
                memcpy(&p_open_tok, &f1, sizeof(f1));
                memcpy(&p_get_tok, &f2, sizeof(f2));
                memcpy(&p_eq_sid, &f3, sizeof(f3));
            } else {
                FreeLibrary(advapi);
            }
        }
        loaded = true;
    }
    if (!p_open_tok || !p_get_tok || !p_eq_sid) return false;

    HANDLE self_tok = NULL;
    HANDLE peer_proc = NULL;
    HANDLE peer_tok = NULL;
    PTOKEN_USER self_user = NULL;
    PTOKEN_USER peer_user = NULL;
    bool ok = false;

    if (!p_open_tok(GetCurrentProcess(), TOKEN_QUERY, &self_tok)) goto done;
    if (!win_read_token_user(self_tok, p_get_tok, &self_user)) goto done;
    peer_proc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, peer_pid);
    if (!peer_proc) goto done;
    if (!p_open_tok(peer_proc, TOKEN_QUERY, &peer_tok)) goto done;
    if (!win_read_token_user(peer_tok, p_get_tok, &peer_user)) goto done;
    ok = p_eq_sid(self_user->User.Sid, peer_user->User.Sid) != 0;

done:
    free(peer_user);
    free(self_user);
    if (peer_tok) CloseHandle(peer_tok);
    if (peer_proc) CloseHandle(peer_proc);
    if (self_tok) CloseHandle(self_tok);
    return ok;
}
#endif

static bool verify_peer_credentials(thin_sock_t fd) {
#if defined(__APPLE__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
    uid_t peer_uid = (uid_t)-1;
    gid_t peer_gid = (gid_t)-1;
    if (getpeereid(fd, &peer_uid, &peer_gid) != 0 || peer_uid != geteuid()) return false;
    return true;
#elif defined(__linux__)
    struct ucred cred;
    socklen_t cred_len = sizeof(cred);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &cred_len) != 0 ||
        cred_len != sizeof(cred) || cred.uid != geteuid()) {
        return false;
    }
    return true;
#elif defined(_WIN32)
    ULONG peer_pid = 0;
    DWORD bytes_ret = 0;
    if (WSAIoctl(fd, SIO_AF_UNIX_GETPEERPID, NULL, 0, &peer_pid, sizeof(peer_pid),
                 &bytes_ret, NULL, NULL) != 0 ||
        bytes_ret != sizeof(peer_pid) || peer_pid == 0) {
        return false;
    }
    return win_same_user_pid(peer_pid);
#else
    (void)fd;
    return true;
#endif
}

static thin_sock_t uds_connect_timeout(const char *path, int timeout_ms) {
    if (!path || !*path) return THIN_INVALID_SOCK;
#if defined(_WIN32)
    if (!ensure_winsock()) return THIN_INVALID_SOCK;
#endif
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    size_t len = strlen(path);
    if (len >= sizeof(addr.sun_path)) return THIN_INVALID_SOCK;
    size_t addr_len_sz = offsetof(struct sockaddr_un, sun_path) + len + 1;
    addr.sun_family = AF_UNIX;
#if defined(__APPLE__)
    addr.sun_len = (uint8_t)addr_len_sz;
#endif
    memcpy(addr.sun_path, path, len + 1);

#if defined(_WIN32)
    SOCKET fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd == INVALID_SOCKET) return THIN_INVALID_SOCK;
    (void)SetHandleInformation((HANDLE)fd, HANDLE_FLAG_INHERIT, 0);
    u_long nb = 1;
    if (ioctlsocket(fd, FIONBIO, &nb) != 0) {
        closesocket(fd);
        return THIN_INVALID_SOCK;
    }
    int rc = connect(fd, (const struct sockaddr *)&addr, (int)addr_len_sz);
    if (rc != 0) {
        int werr = WSAGetLastError();
        if (werr != WSAEWOULDBLOCK && werr != WSAEINPROGRESS && werr != WSAEALREADY && werr != WSAEINTR) {
            closesocket(fd);
            return THIN_INVALID_SOCK;
        }
        int64_t deadline = now_ms() + timeout_ms;
        for (;;) {
            int64_t rem = deadline - now_ms();
            if (rem < 0) rem = 0;
            WSAPOLLFD pfd = { .fd = fd, .events = POLLWRNORM, .revents = 0 };
            int pr = WSAPoll(&pfd, 1, rem > INT_MAX ? INT_MAX : (int)rem);
            if (pr == SOCKET_ERROR && WSAGetLastError() == WSAEINTR) continue;
            if (pr <= 0) {
                closesocket(fd);
                return THIN_INVALID_SOCK;
            }
            int so_err = 0;
            int so_len = (int)sizeof(so_err);
            if (getsockopt(fd, SOL_SOCKET, SO_ERROR, (char *)&so_err, &so_len) != 0 || so_err != 0) {
                closesocket(fd);
                return THIN_INVALID_SOCK;
            }
            break;
        }
    }
    if (!verify_peer_credentials(fd)) {
        closesocket(fd);
        return THIN_INVALID_SOCK;
    }
    return fd;
#else
    socklen_t addr_len = (socklen_t)addr_len_sz;
#if defined(__linux__)
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
#endif
    if (fd < 0) return -1;
#if !defined(__linux__)
    if (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) < 0) {
        close(fd);
        return -1;
    }
#endif
#ifdef SO_NOSIGPIPE
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif

    int rc = connect(fd, (const struct sockaddr *)&addr, addr_len);
    if (rc != 0) {
        if (errno != EINPROGRESS && errno != EAGAIN && errno != EINTR) {
            close(fd);
            return -1;
        }
        int64_t deadline = now_ms() + timeout_ms;
        for (;;) {
            int64_t rem = deadline - now_ms();
            if (rem < 0) rem = 0;
            struct pollfd pfd = { .fd = fd, .events = POLLOUT, .revents = 0 };
            int pr = poll(&pfd, 1, rem > INT_MAX ? INT_MAX : (int)rem);
            if (pr < 0 && errno == EINTR) continue;
            if (pr <= 0) {
                close(fd);
                return -1;
            }
            int so_err = 0;
            socklen_t so_len = sizeof(so_err);
            if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &so_err, &so_len) != 0 || so_err != 0) {
                close(fd);
                return -1;
            }
            break;
        }
    }
    if (!verify_peer_credentials(fd)) {
        close(fd);
        return -1;
    }
    return fd;
#endif
}

static bool uds_transfer(thin_sock_t fd, uint8_t *buf, size_t len, bool writing, int64_t deadline_ms) {
#if defined(_WIN32)
    size_t off = 0;
    while (off < len) {
        size_t rem_bytes = len - off;
        int chunk = rem_bytes > (size_t)INT_MAX ? INT_MAX : (int)rem_bytes;
        int n = writing ? send(fd, (const char *)(buf + off), chunk, 0)
                        : recv(fd, (char *)(buf + off), chunk, 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n == 0) return false;
        int werr = WSAGetLastError();
        if (werr != WSAEINTR && werr != WSAEWOULDBLOCK) return false;
        int64_t rem = deadline_ms - now_ms();
        if (rem <= 0) return false;
        WSAPOLLFD pfd = { .fd = fd, .events = writing ? POLLWRNORM : POLLRDNORM, .revents = 0 };
        int pr = WSAPoll(&pfd, 1, rem > INT_MAX ? INT_MAX : (int)rem);
        if (pr == SOCKET_ERROR && WSAGetLastError() == WSAEINTR) continue;
        if (pr <= 0) return false;
    }
    return true;
#else
#ifdef MSG_NOSIGNAL
    const int send_flags = MSG_NOSIGNAL;
#else
    const int send_flags = 0;
#endif
    size_t off = 0;
    while (off < len) {
        ssize_t n = writing ? send(fd, buf + off, len - off, send_flags)
                            : recv(fd, buf + off, len - off, 0);
        if (n > 0) {
            off += (size_t)n;
            continue;
        }
        if (n == 0) return false;
        if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK) return false;
        int64_t rem = deadline_ms - now_ms();
        if (rem <= 0) return false;
        struct pollfd pfd = { .fd = fd, .events = writing ? POLLOUT : POLLIN, .revents = 0 };
        int pr = poll(&pfd, 1, rem > INT_MAX ? INT_MAX : (int)rem);
        if (pr < 0 && errno == EINTR) continue;
        if (pr <= 0) return false;
    }
    return true;
#endif
}

static bool uds_send_frame(thin_sock_t fd, const char *payload, size_t len, int timeout_ms) {
    if (len > KOVA_DAEMON_MAX_FRAME_BYTES) return false;
    uint8_t hdr[4];
    uint32_t ulen = (uint32_t)len;
    hdr[0] = (uint8_t)(ulen & 0xffu);
    hdr[1] = (uint8_t)((ulen >> 8) & 0xffu);
    hdr[2] = (uint8_t)((ulen >> 16) & 0xffu);
    hdr[3] = (uint8_t)((ulen >> 24) & 0xffu);
    int64_t deadline = now_ms() + timeout_ms;
    if (!uds_transfer(fd, hdr, 4, true, deadline)) return false;
    if (len == 0) return true;
    return uds_transfer(fd, (uint8_t *)(uintptr_t)payload, len, true, deadline);
}

static bool uds_recv_frame(thin_sock_t fd, ThinBuf *out, int timeout_ms) {
    int64_t deadline = now_ms() + timeout_ms;
    uint8_t hdr[4];
    if (!uds_transfer(fd, hdr, 4, false, deadline)) return false;
    uint32_t len = (uint32_t)hdr[0] | ((uint32_t)hdr[1] << 8) |
                   ((uint32_t)hdr[2] << 16) | ((uint32_t)hdr[3] << 24);
    if (len > KOVA_DAEMON_MAX_FRAME_BYTES) return false;
    if (!buf_reserve(out, len)) return false;
    if (len > 0) {
        if (!uds_transfer(fd, (uint8_t *)out->data, len, false, deadline)) return false;
    }
    out->len = len;
    out->data[len] = '\0';
    return true;
}

/* -------------------------------------------------------------------------- */
/* Minimal RFC-8259 JSON parser for flat daemon responses                     */
/* -------------------------------------------------------------------------- */

typedef struct {
    const char *p;
    const char *end;
} JsonCur;

static void json_skip_ws(JsonCur *c) {
    while (c->p < c->end) {
        char ch = *c->p;
        if (ch == ' ' || ch == '\t' || ch == '\r' || ch == '\n') {
            c->p++;
        } else {
            break;
        }
    }
}

static int hex_val(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return 10 + (ch - 'a');
    if (ch >= 'A' && ch <= 'F') return 10 + (ch - 'A');
    return -1;
}

static bool parse_hex4(const char *p, uint32_t *out) {
    uint32_t v = 0;
    for (int i = 0; i < 4; ++i) {
        int d = hex_val(p[i]);
        if (d < 0) return false;
        v = (v << 4) | (uint32_t)d;
    }
    *out = v;
    return true;
}

static bool buf_append_utf8(ThinBuf *b, uint32_t cp) {
    if (cp <= 0x7fu) {
        return buf_append_char(b, (char)cp);
    }
    if (cp <= 0x7ffu) {
        char u[2] = { (char)(0xc0u | (cp >> 6)), (char)(0x80u | (cp & 0x3fu)) };
        return buf_append_mem(b, u, 2);
    }
    if (cp <= 0xffffu) {
        char u[3] = {
            (char)(0xe0u | (cp >> 12)),
            (char)(0x80u | ((cp >> 6) & 0x3fu)),
            (char)(0x80u | (cp & 0x3fu)),
        };
        return buf_append_mem(b, u, 3);
    }
    if (cp <= 0x10ffffu) {
        char u[4] = {
            (char)(0xf0u | (cp >> 18)),
            (char)(0x80u | ((cp >> 12) & 0x3fu)),
            (char)(0x80u | ((cp >> 6) & 0x3fu)),
            (char)(0x80u | (cp & 0x3fu)),
        };
        return buf_append_mem(b, u, 4);
    }
    return false;
}

static bool json_parse_string(JsonCur *c, ThinBuf *out) {
    json_skip_ws(c);
    if (c->p >= c->end || *c->p != '"') return false;
    c->p++;
    if (out) out->len = 0;
    if (out && out->data) out->data[0] = '\0';

    while (c->p < c->end) {
        const char *start = c->p;
        while (c->p < c->end && (unsigned char)*c->p >= 0x20 && *c->p != '"' && *c->p != '\\') {
            c->p++;
        }
        if (out && c->p > start) {
            if (!buf_append_mem(out, start, (size_t)(c->p - start))) return false;
        }
        if (c->p >= c->end) return false;
        char ch = *c->p++;
        if (ch == '"') {
            if (out && !buf_reserve(out, 0)) return false;
            if (out && out->data) out->data[out->len] = '\0';
            return true;
        }
        if (ch != '\\' || c->p >= c->end) return false;
        char esc = *c->p++;
        char lit = 0;
        switch (esc) {
            case '"':  lit = '"'; break;
            case '\\': lit = '\\'; break;
            case '/':  lit = '/'; break;
            case 'b':  lit = '\b'; break;
            case 'f':  lit = '\f'; break;
            case 'n':  lit = '\n'; break;
            case 'r':  lit = '\r'; break;
            case 't':  lit = '\t'; break;
            case 'u': {
                if (c->end - c->p < 4) return false;
                uint32_t cp = 0;
                if (!parse_hex4(c->p, &cp)) return false;
                c->p += 4;
                if (cp >= 0xd800u && cp <= 0xdbffu && c->end - c->p >= 6 &&
                    c->p[0] == '\\' && c->p[1] == 'u') {
                    uint32_t low = 0;
                    if (parse_hex4(c->p + 2, &low) && low >= 0xdc00u && low <= 0xdfffu) {
                        c->p += 6;
                        cp = 0x10000u + (((cp - 0xd800u) << 10) | (low - 0xdc00u));
                    }
                }
                if (out && !buf_append_utf8(out, cp)) return false;
                continue;
            }
            default:
                return false;
        }
        if (out && !buf_append_char(out, lit)) return false;
    }
    return false;
}

static bool json_parse_bool(JsonCur *c, bool *out) {
    json_skip_ws(c);
    if (c->end - c->p >= 4 && memcmp(c->p, "true", 4) == 0) {
        c->p += 4;
        *out = true;
        return true;
    }
    if (c->end - c->p >= 5 && memcmp(c->p, "false", 5) == 0) {
        c->p += 5;
        *out = false;
        return true;
    }
    return false;
}

static bool json_parse_i64(JsonCur *c, int64_t *out) {
    json_skip_ws(c);
    const char *p = c->p;
    if (p >= c->end) return false;

    bool neg = false;
    if (*p == '-') {
        neg = true;
        p++;
        if (p >= c->end) return false;
    }

    uint64_t acc = 0;
    if (*p == '0') {
        p++;
        if (p < c->end && *p >= '0' && *p <= '9') return false;
    } else if (*p >= '1' && *p <= '9') {
        uint64_t limit = neg ? ((uint64_t)INT64_MAX + 1ULL) : (uint64_t)INT64_MAX;
        while (p < c->end && *p >= '0' && *p <= '9') {
            uint64_t digit = (uint64_t)(*p - '0');
            if (acc > (limit - digit) / 10ULL) return false;
            acc = acc * 10ULL + digit;
            p++;
        }
    } else {
        return false;
    }

    if (p < c->end && (*p == '.' || *p == 'e' || *p == 'E')) {
        return false;
    }

    if (neg) {
        if (acc == (uint64_t)INT64_MAX + 1ULL) {
            *out = INT64_MIN;
        } else {
            *out = -(int64_t)acc;
        }
    } else {
        *out = (int64_t)acc;
    }
    c->p = p;
    return true;
}

static bool json_skip_number(JsonCur *c) {
    const char *p = c->p;
    if (p >= c->end) return false;
    if (*p == '-') {
        p++;
        if (p >= c->end) return false;
    }
    if (*p == '0') {
        p++;
        if (p < c->end && *p >= '0' && *p <= '9') return false;
    } else if (*p >= '1' && *p <= '9') {
        p++;
        while (p < c->end && *p >= '0' && *p <= '9') p++;
    } else {
        return false;
    }
    if (p < c->end && *p == '.') {
        p++;
        if (p >= c->end || *p < '0' || *p > '9') return false;
        while (p < c->end && *p >= '0' && *p <= '9') p++;
    }
    if (p < c->end && (*p == 'e' || *p == 'E')) {
        p++;
        if (p < c->end && (*p == '+' || *p == '-')) p++;
        if (p >= c->end || *p < '0' || *p > '9') return false;
        while (p < c->end && *p >= '0' && *p <= '9') p++;
    }
    c->p = p;
    return true;
}

static bool json_skip_value_depth(JsonCur *c, size_t depth) {
    json_skip_ws(c);
    if (c->p >= c->end) return false;
    char ch = *c->p;
    if (ch == '"') return json_parse_string(c, NULL);
    if (ch == '{') {
        if (depth >= KOVA_JSON_MAX_DEPTH) return false;
        c->p++;
        json_skip_ws(c);
        if (c->p < c->end && *c->p == '}') {
            c->p++;
            return true;
        }
        for (;;) {
            if (!json_parse_string(c, NULL)) return false;
            json_skip_ws(c);
            if (c->p >= c->end || *c->p != ':') return false;
            c->p++;
            if (!json_skip_value_depth(c, depth + 1)) return false;
            json_skip_ws(c);
            if (c->p >= c->end) return false;
            if (*c->p == ',') {
                c->p++;
                continue;
            }
            if (*c->p == '}') {
                c->p++;
                return true;
            }
            return false;
        }
    }
    if (ch == '[') {
        if (depth >= KOVA_JSON_MAX_DEPTH) return false;
        c->p++;
        json_skip_ws(c);
        if (c->p < c->end && *c->p == ']') {
            c->p++;
            return true;
        }
        for (;;) {
            if (!json_skip_value_depth(c, depth + 1)) return false;
            json_skip_ws(c);
            if (c->p >= c->end) return false;
            if (*c->p == ',') {
                c->p++;
                continue;
            }
            if (*c->p == ']') {
                c->p++;
                return true;
            }
            return false;
        }
    }
    if (c->end - c->p >= 4 && memcmp(c->p, "true", 4) == 0) { c->p += 4; return true; }
    if (c->end - c->p >= 5 && memcmp(c->p, "false", 5) == 0) { c->p += 5; return true; }
    if (c->end - c->p >= 4 && memcmp(c->p, "null", 4) == 0) { c->p += 4; return true; }
    return json_skip_number(c);
}

typedef struct {
    bool ok;
    int64_t exit_code;
    ThinBuf error;
    ThinBuf out;
    ThinBuf err;
} DaemonExecResp;

static bool parse_exec_response(const char *raw, size_t len, DaemonExecResp *resp) {
    memset(resp, 0, sizeof(*resp));
    resp->exit_code = 1;
    buf_init(&resp->error);
    buf_init(&resp->out);
    buf_init(&resp->err);

    const char *base = raw ? raw : "";
    if (!raw) len = 0;
    JsonCur c = { base, base + len };
    json_skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return false;
    c.p++;
    json_skip_ws(&c);
    if (c.p < c.end && *c.p == '}') {
        c.p++;
        json_skip_ws(&c);
        return c.p == c.end;
    }

    ThinBuf key;
    buf_init(&key);
    bool parsed = false;
    for (;;) {
        if (!json_parse_string(&c, &key)) goto done;
        json_skip_ws(&c);
        if (c.p >= c.end || *c.p != ':') goto done;
        c.p++;

        const char *k = key.data ? key.data : "";
        if (strcmp(k, "ok") == 0) {
            if (!json_parse_bool(&c, &resp->ok)) goto done;
        } else if (strcmp(k, "exit_code") == 0) {
            if (!json_parse_i64(&c, &resp->exit_code)) goto done;
        } else if (strcmp(k, "error") == 0) {
            if (!json_parse_string(&c, &resp->error)) goto done;
        } else if (strcmp(k, "stdout") == 0) {
            if (!json_parse_string(&c, &resp->out)) goto done;
        } else if (strcmp(k, "stderr") == 0) {
            if (!json_parse_string(&c, &resp->err)) goto done;
        } else {
            if (!json_skip_value_depth(&c, 1)) goto done;
        }

        json_skip_ws(&c);
        if (c.p >= c.end) goto done;
        if (*c.p == ',') {
            c.p++;
            continue;
        }
        if (*c.p == '}') {
            c.p++;
            json_skip_ws(&c);
            parsed = (c.p == c.end);
            break;
        }
        goto done;
    }

done:
    buf_free(&key);
    return parsed;
}

static bool parse_ok_response(const char *raw, size_t len, bool *ok_out) {
    *ok_out = false;
    const char *base = raw ? raw : "";
    if (!raw) len = 0;
    JsonCur c = { base, base + len };
    json_skip_ws(&c);
    if (c.p >= c.end || *c.p != '{') return false;
    c.p++;
    json_skip_ws(&c);
    if (c.p < c.end && *c.p == '}') {
        c.p++;
        json_skip_ws(&c);
        return c.p == c.end;
    }

    ThinBuf key;
    buf_init(&key);
    bool parsed = false;
    for (;;) {
        if (!json_parse_string(&c, &key)) goto done;
        json_skip_ws(&c);
        if (c.p >= c.end || *c.p != ':') goto done;
        c.p++;
        if (key.data && strcmp(key.data, "ok") == 0) {
            if (!json_parse_bool(&c, ok_out)) goto done;
        } else {
            if (!json_skip_value_depth(&c, 1)) goto done;
        }
        json_skip_ws(&c);
        if (c.p >= c.end) goto done;
        if (*c.p == ',') { c.p++; continue; }
        if (*c.p == '}') {
            c.p++;
            json_skip_ws(&c);
            parsed = (c.p == c.end);
            break;
        }
        goto done;
    }
done:
    buf_free(&key);
    return parsed;
}

/* -------------------------------------------------------------------------- */
/* Detached daemon auto-spawn                                                 */
/* -------------------------------------------------------------------------- */

static char **host_environ(void) {
#if defined(_WIN32)
    return _environ;
#elif defined(__APPLE__)
    return *_NSGetEnviron();
#else
    return environ;
#endif
}

static int64_t daemon_idle_secs_from_env(void) {
    const char *raw = getenv("KOVA_DAEMON_IDLE_SECS");
    if (!raw || !*raw) return KOVA_DAEMON_DEFAULT_IDLE_SECS;
    for (const char *p = raw; *p; ++p) {
        if (*p < '0' || *p > '9') return KOVA_DAEMON_DEFAULT_IDLE_SECS;
    }
    errno = 0;
    unsigned long long val = strtoull(raw, NULL, 10);
    if (errno == ERANGE || val > 86400ULL * 30ULL) return 86400LL * 30LL;
    return (int64_t)val;
}

#if defined(_WIN32)
static bool append_win_cmdline_arg(ThinBuf *cmd, const char *arg) {
    if (cmd->len > 0 && !buf_append_char(cmd, ' ')) return false;
    if (!buf_append_char(cmd, '"')) return false;
    while (*arg) {
        size_t slashes = 0;
        while (*arg == '\\') {
            ++slashes;
            ++arg;
        }
        if (*arg == '"' || *arg == '\0') slashes *= 2;
        if (*arg == '"') ++slashes;
        for (size_t i = 0; i < slashes; ++i) {
            if (!buf_append_char(cmd, '\\')) return false;
        }
        if (*arg) {
            if (!buf_append_char(cmd, *arg)) return false;
            ++arg;
        }
    }
    return buf_append_char(cmd, '"');
}

static char *build_win_daemon_env_block(void) {
    char **orig_env = host_environ();
    ThinBuf env_buf;
    buf_init(&env_buf);
    for (size_t i = 0; orig_env && orig_env[i]; ++i) {
        if (_strnicmp(orig_env[i], "KOVA_DAEMON=", 12) == 0) continue;
        if (!buf_append_mem(&env_buf, orig_env[i], strlen(orig_env[i]) + 1)) {
            buf_free(&env_buf);
            return NULL;
        }
    }
    if (!buf_append_mem(&env_buf, "KOVA_DAEMON=0", sizeof("KOVA_DAEMON=0")) ||
        !buf_append_char(&env_buf, '\0')) {
        buf_free(&env_buf);
        return NULL;
    }
    return env_buf.data;
}

static thin_proc_t spawn_daemon_detached(const char *core_bin, const char *sock_path) {
    char idle_str[32];
    snprintf(idle_str, sizeof(idle_str), "%lld", (long long)daemon_idle_secs_from_env());

    const char *spawn_argv[8] = {
        core_bin, "daemon", "serve", "--socket", sock_path, "--idle-secs", idle_str, NULL
    };

    ThinBuf cmdline;
    buf_init(&cmdline);
    for (int i = 0; spawn_argv[i]; ++i) {
        if (!append_win_cmdline_arg(&cmdline, spawn_argv[i])) {
            buf_free(&cmdline);
            return THIN_INVALID_PROC;
        }
    }
    char *env_block = build_win_daemon_env_block();
    if (!env_block) {
        buf_free(&cmdline);
        return THIN_INVALID_PROC;
    }

    SECURITY_ATTRIBUTES sa;
    sa.nLength = sizeof(sa);
    sa.lpSecurityDescriptor = NULL;
    sa.bInheritHandle = TRUE;
    HANDLE nul_in = CreateFileA("NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                &sa, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    HANDLE nul_out = CreateFileA("NUL", GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                 &sa, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    HANDLE proc_handle = THIN_INVALID_PROC;
    if (nul_in != INVALID_HANDLE_VALUE && nul_out != INVALID_HANDLE_VALUE) {
        STARTUPINFOA si;
        ZeroMemory(&si, sizeof(si));
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdInput = nul_in;
        si.hStdOutput = nul_out;
        si.hStdError = nul_out;
        PROCESS_INFORMATION pi;
        ZeroMemory(&pi, sizeof(pi));
        if (CreateProcessA(core_bin, cmdline.data, NULL, NULL, TRUE,
                           DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                           env_block, NULL, &si, &pi)) {
            CloseHandle(pi.hThread);
            proc_handle = pi.hProcess;
        }
    }
    if (nul_in != INVALID_HANDLE_VALUE) CloseHandle(nul_in);
    if (nul_out != INVALID_HANDLE_VALUE) CloseHandle(nul_out);
    free(env_block);
    buf_free(&cmdline);
    return proc_handle;
}
#else
static thin_proc_t spawn_daemon_detached(const char *core_bin, const char *sock_path) {
    char idle_str[32];
    snprintf(idle_str, sizeof(idle_str), "%lld", (long long)daemon_idle_secs_from_env());

    char *spawn_argv[8];
    spawn_argv[0] = (char *)(uintptr_t)core_bin;
    spawn_argv[1] = (char *)(uintptr_t)"daemon";
    spawn_argv[2] = (char *)(uintptr_t)"serve";
    spawn_argv[3] = (char *)(uintptr_t)"--socket";
    spawn_argv[4] = (char *)(uintptr_t)sock_path;
    spawn_argv[5] = (char *)(uintptr_t)"--idle-secs";
    spawn_argv[6] = idle_str;
    spawn_argv[7] = NULL;

    /* Copy environ with KOVA_DAEMON=0 so the spawned daemon doesn't self-forward. */
    char **orig_env = host_environ();
    size_t env_count = 0;
    while (orig_env && orig_env[env_count]) env_count++;
    char **child_env = (char **)calloc(env_count + 2, sizeof(char *));
    if (!child_env) return -1;
    size_t out_i = 0;
    for (size_t i = 0; i < env_count; ++i) {
        if (strncmp(orig_env[i], "KOVA_DAEMON=", 12) == 0) continue;
        child_env[out_i++] = orig_env[i];
    }
    child_env[out_i++] = (char *)(uintptr_t)"KOVA_DAEMON=0";
    child_env[out_i] = NULL;

    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    bool actions_ready = false;
    bool attrs_ready = false;
    int err = posix_spawn_file_actions_init(&actions);
    if (err == 0) {
        actions_ready = true;
        err = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0);
        if (!err) err = posix_spawn_file_actions_addopen(&actions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0);
        if (!err) err = posix_spawn_file_actions_adddup2(&actions, STDOUT_FILENO, STDERR_FILENO);
    }
    if (!err) {
        err = posix_spawnattr_init(&attrs);
        if (err == 0) attrs_ready = true;
    }
    if (!err) {
        sigset_t unblocked, defaults;
        sigemptyset(&unblocked);
        sigemptyset(&defaults);
        sigaddset(&defaults, SIGINT);
        sigaddset(&defaults, SIGTERM);
        sigaddset(&defaults, SIGPIPE);
        short flags = POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF;
#ifdef POSIX_SPAWN_SETSID
        flags |= POSIX_SPAWN_SETSID;
#endif
#if defined(__APPLE__)
        flags |= POSIX_SPAWN_CLOEXEC_DEFAULT;
#endif
        err = posix_spawnattr_setsigmask(&attrs, &unblocked);
        if (!err) err = posix_spawnattr_setsigdefault(&attrs, &defaults);
        if (!err) err = posix_spawnattr_setflags(&attrs, flags);
    }

    pid_t child = -1;
    if (!err) {
        err = posix_spawn(&child, core_bin, &actions, &attrs, spawn_argv, child_env);
    }
    if (attrs_ready) posix_spawnattr_destroy(&attrs);
    if (actions_ready) posix_spawn_file_actions_destroy(&actions);
    free(child_env);
    return err == 0 ? child : -1;
}
#endif

/* -------------------------------------------------------------------------- */
/* Request builders & handlers                                                */
/* -------------------------------------------------------------------------- */

static bool env_excluded_for_client(const char *key, size_t klen) {
    if (klen == 11 && memcmp(key, "KOVA_DAEMON", 11) == 0) return true;
    if (klen == 16 && memcmp(key, "KOVA_DAEMON_SOCK", 16) == 0) return true;
    if (klen == 18 && memcmp(key, "KOVA_DAEMON_STRICT", 18) == 0) return true;
    if (klen == 21 && memcmp(key, "KOVA_DAEMON_IDLE_SECS", 21) == 0) return true;
    return false;
}

static bool build_exec_request(ThinBuf *req, const char *compiler_digest, const char *cwd,
                               int argc, char *const *argv) {
    if (!buf_append_cstr(req, "{\"op\":\"exec\",\"protocol_version\":")) return false;
    if (!buf_append_i64(req, KOVA_DAEMON_PROTOCOL_VERSION)) return false;
    if (!buf_append_cstr(req, ",\"compiler_digest\":")) return false;
    if (!buf_append_json_cstr(req, compiler_digest)) return false;
    if (!buf_append_cstr(req, ",\"cwd\":")) return false;
    if (!buf_append_json_cstr(req, cwd)) return false;
    if (!buf_append_cstr(req, ",\"argv\":[")) return false;
    for (int i = 0; i < argc; ++i) {
        if (i > 0 && !buf_append_char(req, ',')) return false;
        if (!buf_append_json_cstr(req, argv[i])) return false;
    }
    if (!buf_append_cstr(req, "],\"env\":[")) return false;

    char **envp = host_environ();
    bool first_env = true;
    for (size_t i = 0; envp && envp[i]; ++i) {
        const char *entry = envp[i];
        const char *eq = strchr(entry, '=');
        if (!eq || eq == entry) continue;
        size_t klen = (size_t)(eq - entry);
        if (env_excluded_for_client(entry, klen)) continue;
        const char *val = eq + 1;
        if (!first_env && !buf_append_char(req, ',')) return false;
        first_env = false;
        if (!buf_append_cstr(req, "{\"k\":")) return false;
        if (!buf_append_json_str(req, entry, klen)) return false;
        if (!buf_append_cstr(req, ",\"v\":")) return false;
        if (!buf_append_json_cstr(req, val)) return false;
        if (!buf_append_char(req, '}')) return false;
    }
    return buf_append_cstr(req, "]}");
}

static int exec_core_replace(const char *core_bin, char **argv) {
#if defined(_WIN32)
    (void)_execv(core_bin, (const char *const *)argv);
#else
    execv(core_bin, argv);
#endif
    return 127;
}

static bool daemon_rpc(const char *sock_path, const char *req_json, size_t req_len,
                       int connect_ms, int io_ms, ThinBuf *resp_out) {
    thin_sock_t fd = uds_connect_timeout(sock_path, connect_ms);
    if (!thin_sock_valid(fd)) return false;
    bool ok = uds_send_frame(fd, req_json, req_len, io_ms) &&
              uds_recv_frame(fd, resp_out, io_ms);
    thin_sock_close(fd);
    return ok;
}

static int handle_daemon_status_or_stop(const char *core_bin, int argc, char **argv) {
    const char *sub = argv[2];
    bool is_stop = (strcmp(sub, "stop") == 0);
    bool json_mode = false;
    const char *sock_override = NULL;

    for (int i = 3; i < argc; ++i) {
        const char *arg = argv[i];
        if (strcmp(arg, "--json") == 0) {
            json_mode = true;
            continue;
        }
        if (strcmp(arg, "--socket") == 0) {
            if (i + 1 >= argc) {
                return exec_core_replace(core_bin, argv);
            }
            sock_override = argv[++i];
            continue;
        }
        if (strncmp(arg, "--socket=", 9) == 0) {
            sock_override = arg + 9;
            continue;
        }
        /* --help, -h, unknown options -> delegate exact usage/error to full binary */
        return exec_core_replace(core_bin, argv);
    }

    char cache_root[PATH_MAX];
    resolve_cache_root(cache_root, sizeof(cache_root));
    char digest[65] = {0};
    if ((!sock_override || !*sock_override) && (!getenv("KOVA_DAEMON_SOCK") || !*getenv("KOVA_DAEMON_SOCK"))) {
        if (!compute_compiler_digest(core_bin, cache_root, digest)) digest[0] = '\0';
    } else if (json_mode && !is_stop) {
        if (!compute_compiler_digest(core_bin, cache_root, digest)) digest[0] = '\0';
    }

    char sock_path[PATH_MAX];
    resolve_socket_path(sock_override, cache_root, digest, sock_path, sizeof(sock_path));

    if (is_stop) {
        const char *stop_req = "{\"op\":\"stop\",\"protocol_version\":1}";
        ThinBuf resp;
        buf_init(&resp);
        if (daemon_rpc(sock_path, stop_req, strlen(stop_req), 500, 2000, &resp)) {
            int64_t deadline = now_ms() + 3000;
            const char *ping_req = "{\"op\":\"ping\",\"protocol_version\":1}";
            while (now_ms() <= deadline) {
                ThinBuf pong;
                buf_init(&pong);
                bool ok_val = false;
                bool alive = daemon_rpc(sock_path, ping_req, strlen(ping_req), 100, 100, &pong) &&
                             parse_ok_response(pong.data ? pong.data : "", pong.len, &ok_val) && ok_val;
                buf_free(&pong);
#if defined(_WIN32)
                bool exists = (GetFileAttributesA(sock_path) != INVALID_FILE_ATTRIBUTES);
#else
                bool exists = (access(sock_path, F_OK) == 0);
#endif
                if (!alive && !exists) break;
                sleep_ms(10);
            }
        }
        buf_free(&resp);

        ThinBuf out;
        buf_init(&out);
        bool ok = false;
        if (json_mode) {
            ok = buf_append_cstr(&out, "{\"ok\":true,\"running\":false,\"stopped\":true,\"socket\":") &&
                 buf_append_json_cstr(&out, sock_path) &&
                 buf_append_cstr(&out, "}\n");
        } else {
            ok = buf_append_cstr(&out, "kova daemon stopped (") &&
                 buf_append_cstr(&out, sock_path) &&
                 buf_append_cstr(&out, ")\n");
        }
        bool w = ok && write_all_fd(STDOUT_FILENO, out.data, out.len);
        buf_free(&out);
        return w ? 0 : 2;
    }

    /* status */
    const char *status_req = "{\"op\":\"status\",\"protocol_version\":1}";
    ThinBuf resp;
    buf_init(&resp);
    if (daemon_rpc(sock_path, status_req, strlen(status_req), 300, 2000, &resp)) {
        ThinBuf out;
        buf_init(&out);
        bool ok = false;
        if (json_mode) {
            ok = buf_append_mem(&out, resp.data ? resp.data : "", resp.len) &&
                 buf_append_char(&out, '\n');
        } else {
            ok = buf_append_cstr(&out, "kova daemon running (") &&
                 buf_append_cstr(&out, sock_path) &&
                 buf_append_cstr(&out, ")\n");
        }
        buf_free(&resp);
        bool w = ok && write_all_fd(STDOUT_FILENO, out.data, out.len);
        buf_free(&out);
        return w ? 0 : 2;
    }
    buf_free(&resp);

    ThinBuf out;
    buf_init(&out);
    bool ok = false;
    if (json_mode) {
        ok = buf_append_cstr(&out, "{\"ok\":true,\"running\":false,\"socket\":") &&
             buf_append_json_cstr(&out, sock_path) &&
             buf_append_cstr(&out, ",\"protocol_version\":1,\"compiler_digest\":") &&
             buf_append_json_cstr(&out, digest) &&
             buf_append_cstr(&out, ",\"sessions\":[]}\n");
    } else {
        ok = buf_append_cstr(&out, "kova daemon stopped (") &&
             buf_append_cstr(&out, sock_path) &&
             buf_append_cstr(&out, ")\n");
    }
    bool w = ok && write_all_fd(STDOUT_FILENO, out.data, out.len);
    buf_free(&out);
    return w ? 0 : 2;
}

static void fallback_execv_core(const char *core_bin, char **fallback_argv) {
#if defined(_WIN32)
    (void)_putenv_s("KOVA_DAEMON", "0");
    (void)SetEnvironmentVariableA("KOVA_DAEMON", "0");
#else
    (void)setenv("KOVA_DAEMON", "0", 1);
#endif
    (void)exec_core_replace(core_bin, fallback_argv);
    fprintf(stderr, "kova-thin: failed to exec %s: %s\n", core_bin, strerror(errno));
    _exit(127);
}

static bool is_daemon_compile_cmd(const char *cmd) {
    return strcmp(cmd, "check") == 0 || strcmp(cmd, "build") == 0 ||
           strcmp(cmd, "run") == 0 || strcmp(cmd, "test") == 0;
}

typedef struct {
    bool has_no_daemon;
    bool has_watch;
    bool has_watch_bounded;
    bool has_stdin;
} ThinClientRouteFlags;

static bool is_watch_cycles_arg_value(const char *s) {
    return s != NULL && s[0] != '\0' && s[0] != '-';
}

static void collect_client_route_args(int argc, char **argv,
                                      char **daemon_argv, int *d_argc_out,
                                      char **fallback_argv, int *f_argc_out,
                                      ThinClientRouteFlags *flags) {
    memset(flags, 0, sizeof(*flags));
    int d_argc = 0;
    int f_argc = 0;
    if (daemon_argv) {
        daemon_argv[d_argc++] = argv[0];
        daemon_argv[d_argc++] = argv[1];
    }
    if (fallback_argv) {
        fallback_argv[f_argc++] = argv[0];
        fallback_argv[f_argc++] = argv[1];
    }

    bool after_delim = false;
    for (int i = 2; i < argc; ++i) {
        char *arg = argv[i];
        if (!after_delim) {
            if (strcmp(arg, "--") == 0) {
                after_delim = true;
            } else if (strcmp(arg, "--no-daemon") == 0) {
                flags->has_no_daemon = true;
                continue;
            } else if (strcmp(arg, "--daemon") == 0) {
                continue;
            } else {
                if (strcmp(arg, "--watch") == 0) {
                    flags->has_watch = true;
                } else if (strcmp(arg, "--watch-once") == 0) {
                    flags->has_watch_bounded = true;
                } else if (strncmp(arg, "--watch-cycles=", 15) == 0) {
                    if (arg[15] != '\0') {
                        flags->has_watch_bounded = true;
                    }
                } else if (strcmp(arg, "--watch-cycles") == 0) {
                    if (i + 1 < argc && is_watch_cycles_arg_value(argv[i + 1])) {
                        flags->has_watch_bounded = true;
                        if (daemon_argv) daemon_argv[d_argc++] = arg;
                        if (fallback_argv) fallback_argv[f_argc++] = arg;
                        arg = argv[++i];
                    }
                } else if (strcmp(arg, "-") == 0 || strcmp(arg, "/dev/stdin") == 0) {
                    flags->has_stdin = true;
                }
            }
        }
        if (daemon_argv) daemon_argv[d_argc++] = arg;
        if (fallback_argv) fallback_argv[f_argc++] = arg;
    }
    if (daemon_argv) daemon_argv[d_argc] = NULL;
    if (fallback_argv) fallback_argv[f_argc] = NULL;
    if (d_argc_out) *d_argc_out = d_argc;
    if (f_argc_out) *f_argc_out = f_argc;
}

int main(int argc, char **argv) {
#if defined(_WIN32)
    (void)_setmode(STDOUT_FILENO, _O_BINARY);
    (void)_setmode(STDERR_FILENO, _O_BINARY);
    (void)ensure_winsock();
#endif
#ifdef SIGPIPE
    signal(SIGPIPE, SIG_IGN);
#endif

    const char *argv0 = (argc > 0 && argv[0]) ? argv[0] : "kova";
    char core_bin[PATH_MAX];
    if (!resolve_core_binary(argv0, core_bin, sizeof(core_bin))) {
        fprintf(stderr, "kova-thin: cannot locate kova-core or kova binary (set KOVA_CORE_BIN)\n");
        return 127;
    }

    if (argc < 2) {
        (void)exec_core_replace(core_bin, argv);
        fprintf(stderr, "kova-thin: failed to exec %s: %s\n", core_bin, strerror(errno));
        return 127;
    }

    const char *cmd = argv[1];
    if (strcmp(cmd, "daemon") == 0) {
        if (argc >= 3 && (strcmp(argv[2], "status") == 0 || strcmp(argv[2], "stop") == 0)) {
            return handle_daemon_status_or_stop(core_bin, argc, argv);
        }
        (void)exec_core_replace(core_bin, argv);
        fprintf(stderr, "kova-thin: failed to exec %s: %s\n", core_bin, strerror(errno));
        return 127;
    }

    if (!is_daemon_compile_cmd(cmd)) {
        (void)exec_core_replace(core_bin, argv);
        fprintf(stderr, "kova-thin: failed to exec %s: %s\n", core_bin, strerror(errno));
        return 127;
    }

    /* Filter --no-daemon and --daemon before `--`. */
    char **daemon_argv = (char **)calloc((size_t)argc + 1, sizeof(char *));
    char **fallback_argv = (char **)calloc((size_t)argc + 1, sizeof(char *));
    if (!daemon_argv || !fallback_argv) {
        free(daemon_argv);
        free(fallback_argv);
        return exec_core_replace(core_bin, argv);
    }

    int d_argc = 0;
    int f_argc = 0;
    ThinClientRouteFlags route_flags;
    collect_client_route_args(argc, argv, daemon_argv, &d_argc, fallback_argv, &f_argc, &route_flags);

    const char *env_daemon = getenv("KOVA_DAEMON");
    bool env_disabled = (env_daemon && strcmp(env_daemon, "0") == 0);
    if (route_flags.has_no_daemon || env_disabled ||
        (route_flags.has_watch && !route_flags.has_watch_bounded) ||
        route_flags.has_stdin) {
        free(daemon_argv);
        fallback_execv_core(core_bin, fallback_argv);
    }

    const char *env_strict = getenv("KOVA_DAEMON_STRICT");
    bool strict = (env_strict && strcmp(env_strict, "1") == 0);

    char cache_root[PATH_MAX];
    resolve_cache_root(cache_root, sizeof(cache_root));
    char compiler_digest[65] = {0};
    if (!compute_compiler_digest(core_bin, cache_root, compiler_digest)) {
        compiler_digest[0] = '\0';
    }
    char sock_path[PATH_MAX];
    resolve_socket_path(NULL, cache_root, compiler_digest, sock_path, sizeof(sock_path));

    thin_sock_t fd = uds_connect_timeout(sock_path, KOVA_DAEMON_CONNECT_MS);
    if (!thin_sock_valid(fd)) {
        thin_proc_t child = spawn_daemon_detached(core_bin, sock_path);
        if (thin_proc_valid(child)) {
            int64_t deadline = now_ms() + KOVA_DAEMON_SPAWN_WAIT_MS;
            bool child_exited = false;
            while (!thin_sock_valid(fd) && now_ms() <= deadline) {
                sleep_ms(10);
                fd = uds_connect_timeout(sock_path, KOVA_DAEMON_CONNECT_MS);
                if (thin_sock_valid(fd)) break;
                if (!child_exited) {
#if defined(_WIN32)
                    if (WaitForSingleObject(child, 0) == WAIT_OBJECT_0) {
                        child_exited = true;
                        fd = uds_connect_timeout(sock_path, 50);
                        break;
                    }
#else
                    int st = 0;
                    pid_t wr = waitpid(child, &st, WNOHANG);
                    if (wr == child) {
                        child_exited = true;
                        /* One last connect attempt in case another process won the race. */
                        fd = uds_connect_timeout(sock_path, 50);
                        break;
                    }
#endif
                }
            }
#if defined(_WIN32)
            CloseHandle(child);
#endif
        }
    }

    if (!thin_sock_valid(fd)) {
        free(daemon_argv);
        if (strict) {
            free(fallback_argv);
            fprintf(stderr, "kova: daemon unavailable at %s\n", sock_path);
            return 1;
        }
        fallback_execv_core(core_bin, fallback_argv);
    }

    char cwd_stack[PATH_MAX];
    char *cwd_heap = NULL;
#if defined(_WIN32)
    const char *cwd = _getcwd(cwd_stack, (int)sizeof(cwd_stack));
#else
    const char *cwd = getcwd(cwd_stack, sizeof(cwd_stack));
#endif
    if (!cwd && errno == ERANGE) {
        size_t sz = PATH_MAX * 2;
        while (sz <= 65536) {
            cwd_heap = (char *)malloc(sz);
            if (!cwd_heap) break;
#if defined(_WIN32)
            if (_getcwd(cwd_heap, (int)sz)) {
#else
            if (getcwd(cwd_heap, sz)) {
#endif
                cwd = cwd_heap;
                break;
            }
            free(cwd_heap);
            cwd_heap = NULL;
            if (errno != ERANGE) break;
            sz *= 2;
        }
    }
    if (!cwd) cwd = "";

    ThinBuf req;
    buf_init(&req);
    bool req_ok = build_exec_request(&req, compiler_digest, cwd, d_argc, daemon_argv);
    free(cwd_heap);
    free(daemon_argv);

    ThinBuf raw_resp;
    buf_init(&raw_resp);
    bool io_ok = req_ok &&
                 uds_send_frame(fd, req.data, req.len, KOVA_DAEMON_IO_MS) &&
                 uds_recv_frame(fd, &raw_resp, KOVA_DAEMON_IO_MS);
    thin_sock_close(fd);
    buf_free(&req);

    if (!io_ok) {
        buf_free(&raw_resp);
        if (strict) {
            free(fallback_argv);
            fprintf(stderr, "kova: daemon IPC failed\n");
            return 1;
        }
        fallback_execv_core(core_bin, fallback_argv);
    }

    DaemonExecResp resp;
    bool parsed = parse_exec_response(raw_resp.data ? raw_resp.data : "", raw_resp.len, &resp);
    buf_free(&raw_resp);

    if (!parsed || !resp.ok) {
        const char *err_msg = (parsed && resp.error.data) ? resp.error.data : "invalid daemon response";
        if (strict) {
            fprintf(stderr, "kova: daemon error: %s\n", err_msg);
            buf_free(&resp.error);
            buf_free(&resp.out);
            buf_free(&resp.err);
            free(fallback_argv);
            return 1;
        }
        buf_free(&resp.error);
        buf_free(&resp.out);
        buf_free(&resp.err);
        fallback_execv_core(core_bin, fallback_argv);
    }

    int rc = (int)resp.exit_code;
    if (resp.out.len > 0 && !write_all_fd(STDOUT_FILENO, resp.out.data, resp.out.len)) rc = 2;
    if (resp.err.len > 0 && !write_all_fd(STDERR_FILENO, resp.err.data, resp.err.len)) rc = 2;

    buf_free(&resp.error);
    buf_free(&resp.out);
    buf_free(&resp.err);
    free(fallback_argv);
    return rc;
}
