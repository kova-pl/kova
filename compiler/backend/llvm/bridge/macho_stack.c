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
#include <sys/clonefile.h>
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

static bool find_stack_and_sig(const uint8_t *image, size_t size,
                               size_t *out_field_off, uint64_t *out_current,
                               struct linkedit_data_command *out_sig, bool *out_has_sig) {
    const struct mach_header_64 *header = (const void *)image;
    if (size < sizeof(*header) || header->magic != MH_MAGIC_64 || header->filetype != MH_EXECUTE ||
        header->sizeofcmds > size - sizeof(*header)) return false;
    const struct entry_point_command *entry = NULL;
    const struct linkedit_data_command *sig = NULL;
    size_t pos = sizeof(*header), end = pos + header->sizeofcmds;
    for (uint32_t i = 0; i < header->ncmds; ++i) {
        const struct load_command *cmd = (const void *)(image + pos);
        if (end - pos < sizeof(*cmd) || cmd->cmdsize < sizeof(*cmd) ||
            cmd->cmdsize > end - pos || cmd->cmdsize % 8) return false;
        if (cmd->cmd == LC_MAIN && cmd->cmdsize == sizeof(*entry)) entry = (const void *)cmd;
        if (cmd->cmd == LC_CODE_SIGNATURE && cmd->cmdsize == sizeof(*sig)) sig = (const void *)cmd;
        pos += cmd->cmdsize;
    }
    if (!entry) return false;
    *out_field_off = (size_t)((const uint8_t *)&entry->stacksize - image);
    *out_current = entry->stacksize;
    *out_has_sig = (sig != NULL);
    if (sig != NULL) *out_sig = *sig;
    return true;
}

static bool pwrite_all(int fd, const uint8_t *buf, size_t size, off_t offset) {
    size_t done = 0;
    while (done < size) {
        ssize_t n = pwrite(fd, buf + done, size - done, offset + (off_t)done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        done += (size_t)n;
    }
    return true;
}

static bool clone_and_patch(int src_fd, const char *path, mode_t mode, size_t size,
                            size_t field_off, uint64_t stack, bool has_sig,
                            const uint8_t *page_copy, size_t page_off, size_t page_len,
                            const uint8_t *hash_buf, size_t hash_off) {
    char *tmp = NULL;
    if (asprintf(&tmp, "%s.%u.%u", path, (unsigned)getpid(), arc4random()) < 0) return false;
    // Clone strictly from the already-opened src_fd so a concurrent replacement
    // of `path` cannot mix one executable's patched page with another's clone.
    bool ok = fclonefileat(src_fd, AT_FDCWD, tmp, 0) == 0;
    if (ok) {
        int fd = open(tmp, O_RDWR);
        ok = fd >= 0;
        if (ok) {
            if (has_sig) {
                ok = pwrite_all(fd, page_copy, page_len, (off_t)page_off) &&
                     pwrite_all(fd, hash_buf, CC_SHA256_DIGEST_LENGTH, (off_t)hash_off);
            } else {
                ok = pwrite_all(fd, (const uint8_t *)&stack, sizeof(stack), (off_t)field_off);
            }
            if (ok && (size_t)lseek(fd, 0, SEEK_END) != size) ok = false;
            ok = ok && fchmod(fd, mode) == 0;
            ok = close(fd) == 0 && ok && rename(tmp, path) == 0;
        }
        if (!ok) unlink(tmp);
    }
    free(tmp);
    return ok;
}

static bool compute_updated_page_and_hash(uint8_t *image, size_t size,
                                          size_t field_off, uint64_t stack,
                                          const struct linkedit_data_command *sig,
                                          uint8_t *out_page, size_t *out_page_off,
                                          uint8_t *out_hash, size_t *out_hash_off) {
    size_t start = sig->dataoff, length = sig->datasize;
    if (start > size || length > size - start || length < 20 || field_off >= start) return false;
    uint8_t *blob = image + start;
    if (read_be32(blob) != 0xfade0cc0 || read_be32(blob + 8) != 1 || read_be32(blob + 12) != 0)
        return false;
    size_t offset = read_be32(blob + 16);
    if (offset > length - 20 || length - offset < 40) return false;
    uint8_t *cd = blob + offset;
    if (read_be32(cd) != 0xfade0c02 || !(read_be32(cd + 12) & 2) ||
        cd[36] != CC_SHA256_DIGEST_LENGTH || cd[37] != 2 || cd[39] != 12) return false;
    size_t slot = field_off / 4096;
    size_t hash_rel = read_be32(cd + 16) + slot * CC_SHA256_DIGEST_LENGTH;
    if (slot >= read_be32(cd + 28) || hash_rel + CC_SHA256_DIGEST_LENGTH > length - offset ||
        (slot + 1) * 4096 > start) return false;
    size_t page_off = slot * 4096;
    memcpy(out_page, image + page_off, 4096);
    memcpy(out_page + (field_off - page_off), &stack, sizeof(stack));
    if (CC_SHA256(out_page, 4096, out_hash) == NULL) return false;
    *out_page_off = page_off;
    *out_hash_off = start + offset + hash_rel;
    return true;
}

bool kova_macho_stack(const char *path, const char *const *args, size_t count) {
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
    int src_fd = open(path, O_RDONLY);
    if (src_fd < 0) return false;
    struct stat st;
    bool ok = fstat(src_fd, &st) == 0 && st.st_size > 0;
    size_t size = ok ? (size_t)st.st_size : 0;
    void *image = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE, src_fd, 0);
    if (image == MAP_FAILED) {
        close(src_fd);
        return false;
    }

    size_t field_off = 0;
    uint64_t current = 0;
    struct linkedit_data_command sig;
    bool has_sig = false;
    if (!find_stack_and_sig(image, size, &field_off, &current, &sig, &has_sig)) {
        munmap(image, size);
        close(src_fd);
        return false;
    }
    if (current == stack) {
        munmap(image, size);
        close(src_fd);
        return true;
    }

    // macOS can cache LLD's original signature by inode. Fast path: APFS
    // fclonefileat from src_fd creates a fresh inode in O(1) without path
    // TOCTOU, then we pwrite only the modified LC_MAIN page and its 32-byte
    // CodeDirectory SHA-256 slot.
    uint8_t page_copy[4096];
    uint8_t hash_buf[CC_SHA256_DIGEST_LENGTH];
    size_t page_off = 0, hash_off = 0;
    bool have_patch = !has_sig || compute_updated_page_and_hash(
        image, size, field_off, stack, &sig, page_copy, &page_off, hash_buf, &hash_off);
    if (have_patch &&
        clone_and_patch(src_fd, path, st.st_mode & 0777, size, field_off, stack,
                        has_sig, page_copy, page_off, sizeof(page_copy),
                        hash_buf, hash_off)) {
        munmap(image, size);
        close(src_fd);
        return true;
    }

    // Fallback for filesystems without fclonefileat support: copy to a fresh inode.
    close(src_fd);
    char *tmp;
    ok = set_stack(image, size, stack) && asprintf(&tmp, "%s.XXXXXX", path) >= 0;
    if (ok) {
        int fd = mkstemp(tmp);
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
