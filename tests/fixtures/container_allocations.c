// Only the generated fixture object has its allocator references redirected.
// Runtime archives still call libc directly and keep their own audit totals.
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

extern int64_t keel_rt_audit_alloc_total(void);
static int64_t direct;
static int64_t releases;

void measured_free(void *ptr) {
    if (ptr) ++releases;
    free(ptr);
}

void *measured_malloc(size_t size) {
    ++direct;
    return malloc(size);
}

void *measured_calloc(size_t count, size_t size) {
    ++direct;
    return calloc(count, size);
}

void *measured_realloc(void *ptr, size_t size) {
    ++direct;
    return realloc(ptr, size);
}

int64_t measured_total(void) {
    return direct + keel_rt_audit_alloc_total();
}

extern void keel_fn_main(void);
int main(void) {
    keel_fn_main();
#ifdef CHECK_BLOCK_FREES
    // Five nonempty slabs, each with one payload and one control header.
    return direct == 10 && releases == direct ? 0 : 1;
#endif
    // The reservation and spill phases must exercise the redirected calls.
    return direct > 0 ? 0 : 1;
}
