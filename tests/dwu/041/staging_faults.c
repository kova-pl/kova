#define _GNU_SOURCE
#include <errno.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <stdio.h>
#include <unistd.h>

#ifdef __APPLE__
#define INTERPOSE(result, name, args)                                       \
    static result test_##name args;                                         \
    __attribute__((used, section("__DATA,__interpose")))                    \
    static const struct { const void *replacement, *original; }            \
        interpose_##name = { (const void *)test_##name, (const void *)name }; \
    static result test_##name args
#define CALL_REAL(name, ...) name(__VA_ARGS__)
#else
#include <dlfcn.h>
#define INTERPOSE(result, name, args) result name args
#define CALL_REAL(name, ...) \
    ((__typeof__(&name))dlsym(RTLD_NEXT, #name))(__VA_ARGS__)
#endif

INTERPOSE(int, mkdirat, (int parent, const char *path, mode_t mode))
{
    if (getenv("DWU041_STAGE_ENOSPC")) {
        errno = ENOSPC;
        return -1;
    }
    return CALL_REAL(mkdirat, parent, path, mode);
}

INTERPOSE(int, bind, (int fd, const struct sockaddr *address, socklen_t length))
{
    int result = CALL_REAL(bind, fd, address, length);
    if (result == 0 && address->sa_family == AF_UNIX) {
        const char *from = getenv("DWU041_RENAME_FROM");
        const char *to = getenv("DWU041_RENAME_TO");
        if (from && to && rename(from, to) != 0) {
            perror("rename Unix socket parent");
            abort();
        }
    }
    return result;
}
