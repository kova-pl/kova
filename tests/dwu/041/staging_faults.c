#define _GNU_SOURCE
#include <errno.h>
#include <stdlib.h>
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

INTERPOSE(char *, mkdtemp, (char *path))
{
    if (getenv("DWU041_STAGE_ENOSPC")) {
        errno = ENOSPC;
        return NULL;
    }
    return CALL_REAL(mkdtemp, path);
}
