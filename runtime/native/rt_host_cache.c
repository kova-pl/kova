#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "keel/runtime/rt_host_os.h"

#include <errno.h>
#include <stdio.h>
#include <sys/stat.h>

#if defined(_WIN32)
#include <io.h>
#include <windows.h>
#else
#include <unistd.h>
#if defined(__APPLE__)
#include <sys/clonefile.h>
#endif
#endif

int32_t keel_host_hard_link(const char *source, const char *destination) {
#if defined(_WIN32)
    return CreateHardLinkA(destination, source, NULL) ? 0 : -1;
#else
    return link(source, destination);
#endif
}

int32_t keel_host_clonefile(const char *source, const char *destination, int32_t flags) {
#if defined(__APPLE__)
    return clonefile(source, destination, (uint32_t)flags);
#else
    (void)source;
    (void)destination;
    (void)flags;
    errno = ENOSYS;
    return -1;
#endif
}

int32_t keel_host_file_fileno(int64_t file_handle) {
    FILE *file = (FILE *)(intptr_t)file_handle;
#if defined(_WIN32)
    return _fileno(file);
#else
    return fileno(file);
#endif
}

int64_t keel_host_pwrite(int32_t fd, const uint8_t *bytes, size_t count, int64_t offset) {
#if defined(_WIN32)
    (void)fd;
    (void)bytes;
    (void)count;
    (void)offset;
    errno = ENOSYS;
    return -1;
#else
    return pwrite(fd, bytes, count, (off_t)offset);
#endif
}

int32_t keel_host_fsync(int32_t fd) {
#if defined(_WIN32)
    return _commit(fd);
#else
    return fsync(fd);
#endif
}

int32_t keel_host_lstat_raw(const char *path, keel_host_stat *output) {
#if defined(_WIN32)
    (void)path;
    (void)output;
    errno = ENOSYS;
    return -1;
#else
    struct stat info;
    if (lstat(path, &info) != 0) return -1;
#if defined(__APPLE__)
    const struct timespec mtime = info.st_mtimespec;
    const struct timespec ctime = info.st_ctimespec;
#else
    const struct timespec mtime = info.st_mtim;
    const struct timespec ctime = info.st_ctim;
#endif
    output->device = (uint64_t)info.st_dev;
    output->inode = (uint64_t)info.st_ino;
    output->size = info.st_size;
    output->mtime_ns = (int64_t)((uint64_t)mtime.tv_sec * 1000000000 + (uint64_t)mtime.tv_nsec);
    output->ctime_ns = (int64_t)((uint64_t)ctime.tv_sec * 1000000000 + (uint64_t)ctime.tv_nsec);
    output->mode = (uint32_t)info.st_mode;
    return 0;
#endif
}

#if defined(__APPLE__)
#include <CommonCrypto/CommonDigest.h>

uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output) {
    return CC_SHA256(data, length, output);
}
#else
#include <string.h>

static uint32_t rotate_right(uint32_t value, unsigned bits) {
    return (value >> bits) | (value << (32 - bits));
}

static void sha256_compress(uint32_t state[8], const uint8_t block[64]) {
    static const uint32_t rounds[64] = {
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5,
        0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3,
        0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
        0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
        0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
        0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5,
        0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
        0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    };
    uint32_t words[64];
    for (unsigned i = 0; i < 16; ++i) {
        const uint8_t *word = block + 4 * i;
        words[i] = (uint32_t)word[0] << 24 | (uint32_t)word[1] << 16 |
                   (uint32_t)word[2] << 8 | word[3];
    }
    for (unsigned i = 16; i < 64; ++i) {
        uint32_t x = words[i - 15], y = words[i - 2];
        uint32_t s0 = rotate_right(x, 7) ^ rotate_right(x, 18) ^ (x >> 3);
        uint32_t s1 = rotate_right(y, 17) ^ rotate_right(y, 19) ^ (y >> 10);
        words[i] = words[i - 16] + s0 + words[i - 7] + s1;
    }

    uint32_t a = state[0], b = state[1], c = state[2], d = state[3];
    uint32_t e = state[4], f = state[5], g = state[6], h = state[7];
    for (unsigned i = 0; i < 64; ++i) {
        uint32_t s1 = rotate_right(e, 6) ^ rotate_right(e, 11) ^ rotate_right(e, 25);
        uint32_t choose = (e & f) ^ (~e & g);
        uint32_t t1 = h + s1 + choose + rounds[i] + words[i];
        uint32_t s0 = rotate_right(a, 2) ^ rotate_right(a, 13) ^ rotate_right(a, 22);
        uint32_t majority = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = s0 + majority;
        h = g;
        g = f;
        f = e;
        e = d + t1;
        d = c;
        c = b;
        b = a;
        a = t1 + t2;
    }
    state[0] += a;
    state[1] += b;
    state[2] += c;
    state[3] += d;
    state[4] += e;
    state[5] += f;
    state[6] += g;
    state[7] += h;
}

uint8_t *keel_host_sha256(const uint8_t *data, uint32_t length, uint8_t *output) {
    uint32_t state[8] = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    };
    uint32_t remaining = length;
    while (remaining >= 64) {
        sha256_compress(state, data);
        data += 64;
        remaining -= 64;
    }

    /* Pad to the final eight bytes and store the message length in bits. */
    uint8_t tail[128] = {0};
    if (remaining) memcpy(tail, data, remaining);
    tail[remaining] = 0x80;
    unsigned padded = remaining < 56 ? 64 : 128;
    uint64_t bits = (uint64_t)length * 8;
    for (unsigned i = 0; i < 8; ++i) {
        tail[padded - 1 - i] = (uint8_t)(bits >> (8 * i));
    }
    sha256_compress(state, tail);
    if (padded == 128) sha256_compress(state, tail + 64);

    for (unsigned i = 0; i < 8; ++i) {
        output[4 * i] = (uint8_t)(state[i] >> 24);
        output[4 * i + 1] = (uint8_t)(state[i] >> 16);
        output[4 * i + 2] = (uint8_t)(state[i] >> 8);
        output[4 * i + 3] = (uint8_t)state[i];
    }
    return output;
}
#endif
