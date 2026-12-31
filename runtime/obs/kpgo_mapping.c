#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include "kpgo_internal.h"
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#include <errno.h>
#include <sys/stat.h>

// stat follows both directory and leaf aliases. A missing destination is
// safe to create. Other lookup failures must not bypass the identity check.
int32_t kpgo_distinct_files(const char *input, const char *output) {
    struct stat raw, dst;
    if (stat(input, &raw)) return 0;
    if (stat(output, &dst)) return errno == ENOENT;
    return raw.st_dev != dst.st_dev || raw.st_ino != dst.st_ino;
}

#ifndef KPGO_PATHS_ONLY
static pthread_once_t once = PTHREAD_ONCE_INIT;
static int fork_error;

static void child(void) {
    // Never let an inherited worker or shutdown hook touch the parent's pages.
    if (kpgo_current) {
        munmap(kpgo_current->header, kpgo_current->bytes);
        close((int)kpgo_current->file);
        kpgo_current->header = NULL;
        kpgo_current = NULL;
    }
    kpgo_tls = (kpgo_tls_state){0};
    kpgo_unlock();
}

static void register_fork(void) {
    fork_error = pthread_atfork(kpgo_lock, kpgo_unlock, child);
}

bool kpgo_map(kpgo_mapping *m, const char *output, uint64_t *id) {
    struct timespec t;
    if (pthread_once(&once, register_fork) || fork_error || clock_gettime(CLOCK_REALTIME, &t)) return false;
    *id = ((uint64_t)getpid() << 32) ^ ((uint64_t)t.tv_sec * 1000000000 + t.tv_nsec);
    int n = snprintf(m->path, sizeof m->path, "%s.raw.%016llx", output, (unsigned long long)*id);
    if (n < 0 || (size_t)n >= sizeof m->path) return false;
    int fd = open(m->path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) return false;
    if (!ftruncate(fd, m->bytes)) {
        void *p = mmap(NULL, m->bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (p != MAP_FAILED) {
            m->header = p;
            m->file = fd;
            return true;
        }
    }
    close(fd);
    unlink(m->path);
    return false;
}

bool kpgo_sync(kpgo_mapping *m, bool final) {
    return msync(m->header, m->bytes, final ? MS_SYNC : MS_ASYNC) == 0 &&
           (!final || fsync((int)m->file) == 0);
}

void kpgo_unmap(kpgo_mapping *m) {
    munmap(m->header, m->bytes);
    close((int)m->file);
    m->header = NULL;
}
#endif
#endif
