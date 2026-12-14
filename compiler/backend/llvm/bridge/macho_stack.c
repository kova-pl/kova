// Mach-O LLD accepts -stack_size but leaves LC_MAIN.stacksize at zero.
// Finish the thin executable before publishing it, without an external signer.
#define _DARWIN_C_SOURCE
#include <CommonCrypto/CommonDigest.h>
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <mach-o/loader.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

static uint32_t read_be32(const uint8_t *p) {
    uint32_t value;
    memcpy(&value, p, sizeof(value));
    return ntohl(value);
}

// LLD emits one ad-hoc SHA-256 CodeDirectory. Only the page containing
// the aligned stacksize field changes. Reject other signature layouts.
static bool refresh_page(uint8_t *image, size_t size, size_t field,
                         const struct linkedit_data_command *sig) {
    size_t start = sig->dataoff, length = sig->datasize;
    if (start > size || length > size - start || length < 20 || field >= start) return false;
    uint8_t *blob = image + start;
    if (read_be32(blob) != 0xfade0cc0 || read_be32(blob + 8) != 1 || read_be32(blob + 12) != 0)
        return false;
    size_t offset = read_be32(blob + 16);
    if (offset > length - 20 || length - offset < 40) return false;
    uint8_t *cd = blob + offset;
    if (read_be32(cd) != 0xfade0c02 || !(read_be32(cd + 12) & 2) ||
        cd[36] != CC_SHA256_DIGEST_LENGTH || cd[37] != 2 || cd[39] != 12) return false;
    size_t slot = field / 4096;
    size_t hash = read_be32(cd + 16) + slot * CC_SHA256_DIGEST_LENGTH;
    if (slot >= read_be32(cd + 28) || hash + CC_SHA256_DIGEST_LENGTH > length - offset ||
        (slot + 1) * 4096 > start) return false;
    return CC_SHA256(image + slot * 4096, 4096, cd + hash) != NULL;
}

static bool set_stack(uint8_t *image, size_t size, uint64_t stack) {
    struct mach_header_64 *header = (void *)image;
    if (size < sizeof(*header) || header->magic != MH_MAGIC_64 || header->filetype != MH_EXECUTE ||
        header->sizeofcmds > size - sizeof(*header)) return false;
    struct entry_point_command *entry = NULL;
    struct linkedit_data_command *sig = NULL;
    size_t pos = sizeof(*header), end = pos + header->sizeofcmds;
    for (uint32_t i = 0; i < header->ncmds; ++i) {
        struct load_command *cmd = (void *)(image + pos);
        if (end - pos < sizeof(*cmd) || cmd->cmdsize < sizeof(*cmd) ||
            cmd->cmdsize > end - pos || cmd->cmdsize % 8) return false;
        if (cmd->cmd == LC_MAIN && cmd->cmdsize == sizeof(*entry)) entry = (void *)cmd;
        if (cmd->cmd == LC_CODE_SIGNATURE && cmd->cmdsize == sizeof(*sig)) sig = (void *)cmd;
        pos += cmd->cmdsize;
    }
    if (!entry) return false;
    if (entry->stacksize == stack) return true;
    entry->stacksize = stack;
    return !sig || refresh_page(image, size, (uint8_t *)&entry->stacksize - image, sig);
}

static bool write_all(int fd, const uint8_t *buf, size_t size) {
    const size_t limit = 1u << 30; // Keep each write below Darwin's INT_MAX limit.
    while (size) {
        ssize_t n = write(fd, buf, size < limit ? size : limit);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        buf += n;
        size -= (size_t)n;
    }
    return true;
}

bool keel_macho_stack(const char *path, const char *const *args, size_t count) {
    const char *value = NULL;
    for (size_t i = 0; i + 1 < count; ++i)
        if (!strcmp(args[i], "-stack_size")) value = args[++i];
    if (!value) return true;
    if (value[0] == '0' && (value[1] == 'x' || value[1] == 'X')) value += 2;
    if (!*value || value[strspn(value, "0123456789abcdefABCDEF")]) return false;
    char *end;
    errno = 0;
    uint64_t stack = strtoull(value, &end, 16);
    if (errno == ERANGE || *end || !stack || stack > (UINT64_C(1) << 30) ||
        stack % (uint64_t)getpagesize()) return false;
    int fd = open(path, O_RDONLY);
    if (fd < 0) return false;
    struct stat st;
    bool ok = fstat(fd, &st) == 0 && st.st_size > 0;
    size_t size = ok ? (size_t)st.st_size : 0;
    void *image = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
    close(fd);
    if (image == MAP_FAILED) return false;

    // macOS can cache LLD's original signature by inode. Write the finished
    // image to a fresh inode before making it executable.
    char *tmp;
    ok = set_stack(image, size, stack) && asprintf(&tmp, "%s.XXXXXX", path) >= 0;
    if (ok) {
        fd = mkstemp(tmp);
        ok = fd >= 0;
        if (ok) {
            ok = write_all(fd, image, size) && fchmod(fd, st.st_mode & 0777) == 0;
            ok = close(fd) == 0 && ok && rename(tmp, path) == 0;
            if (!ok) unlink(tmp);
        }
        free(tmp);
    }
    munmap(image, size);
    return ok;
}
