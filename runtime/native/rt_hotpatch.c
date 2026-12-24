#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "keel/runtime/rt_hotpatch.h"
#include "hotpatch_reloc_core.h"

#if defined(_WIN32)

int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path) {
    (void)uds_path;
    if (ctx) memset(ctx, 0, sizeof(*ctx));
    return -1;
}

void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path) {
    (void)ctx;
    (void)uds_path;
}

int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr) {
    (void)ctx;
    (void)name;
    (void)addr;
    return -1;
}

int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms) {
    (void)ctx;
    (void)timeout_ms;
    return -1;
}

uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    (void)ctx;
    (void)slot_idx;
    return 0;
}

int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    (void)ctx;
    (void)slab_id;
    return -1;
}

uintptr_t keel_hp_slot_entry(const keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    (void)ctx;
    (void)slot_idx;
    return 0;
}

#else /* POSIX */

#include <poll.h>
#include <sys/mman.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <dlfcn.h>
#include <limits.h>
#include <time.h>
#include <stdbool.h>
#include <pthread.h>
#include <sys/time.h>
#include "keel/runtime/rt_internal.h"
#ifdef __APPLE__
#include <libkern/OSCacheControl.h>
#endif

#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak)) extern void __register_frame(const void *begin);
__attribute__((weak)) extern void __deregister_frame(const void *begin);
#endif

struct hp_export {
    struct hp_export *next;
    uintptr_t addr;
    char name[];
};
struct hp_slot {
    _Atomic(uintptr_t) entry;
    _Atomic(uintptr_t) *cell;
    const keel_hp_symbol_t *symbol;
    uint32_t legacy_slab, staged_slab;
};
struct hp_block {
    struct hp_block *next;
    uint32_t index;
    struct hp_slot slots[KEEL_HP_BLOCK_SIZE];
};

/* Single writer. Blocks and manifest cells are stable until shutdown. */
static struct hp_slot *hp_slot(keel_dev_ctx_t *ctx, uint32_t id, bool create) {
    if (!ctx) return NULL;
    uint32_t index = id / KEEL_HP_BLOCK_SIZE;
    struct hp_block *b = ctx->blocks;
    while (b && b->index != index)
        b = b->next;
    if (!b && create) {
        b = calloc(1, sizeof(*b));
        if (!b) return NULL;
        b->index = index;
        for (size_t i = 0; i < KEEL_HP_BLOCK_SIZE; i++)
            b->slots[i].cell = &b->slots[i].entry;
        b->next = ctx->blocks;
        ctx->blocks = b;
    }
    return b ? &b->slots[id % KEEL_HP_BLOCK_SIZE] : NULL;
}
static void hp_flush(void *p, size_t n) {
#ifdef __APPLE__
    sys_icache_invalidate(p, n);
#else
    __builtin___clear_cache(p, (char *)p + n);
#endif
}

static void hp_toggle_eh_frame(uintptr_t addr, size_t size, int reg) {
    if (addr == 0 || size == 0) return;
#if defined(__GNUC__) || defined(__clang__)
    if (!__register_frame || !__deregister_frame) return;
#if defined(__APPLE__)
    {
        const uint8_t *p = (const uint8_t *)addr;
        const uint8_t *end = p + size;
        while (p + 8 <= end) {
            uint32_t len = 0;
            uint32_t cie_id = 0;
            memcpy(&len, p, 4);
            if (len == 0 || p + 4 + len > end) break;
            memcpy(&cie_id, p + 4, 4);
            if (cie_id != 0) (reg ? __register_frame : __deregister_frame)(p);
            p += 4 + len;
        }
    }
#else
    (reg ? __register_frame : __deregister_frame)((const void *)addr);
#endif
#else
    (void)reg;
#endif
}
static keel_hp_slab_t *hp_find_slab(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    if (!ctx || slab_id == 0) return NULL;
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (ctx->slabs[i].active && ctx->slabs[i].slab_id == slab_id) return &ctx->slabs[i];
    }
    return NULL;
}
static void hp_destroy_slab(keel_dev_ctx_t *ctx, keel_hp_slab_t *slab) {
    if (!slab) return;
    free(slab->batch_meta);
    slab->batch_meta = NULL;
    if (!slab->active) return;
    if (slab->committed) hp_toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 0);
    if (slab->base && slab->total_bytes > 0) munmap(slab->base, slab->total_bytes);
    memset(slab, 0, sizeof(*slab));
    ctx->reclaimed_slabs_count++;
}
static void hp_rollback(keel_dev_ctx_t *ctx) {
    keel_hp_slab_t *slab = hp_find_slab(ctx, ctx->in_flight_slab_id);
    if (slab && !slab->committed) {
        munmap(slab->base, slab->total_bytes);
        memset(slab, 0, sizeof(*slab));
    }
    ctx->in_flight_slab_id = 0;
}
static int hp_drop_client_and_rollback(keel_dev_ctx_t *ctx) {
    hp_rollback(ctx);
    if (ctx->client_fd >= 0) close(ctx->client_fd);
    ctx->authenticated = 0;
    ctx->client_fd = -1;
    return -1;
}
static int hp_listen(keel_dev_ctx_t *ctx, const char *uds_path) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (!ctx || !uds_path || !uds_path[0]) return EINVAL;
    if (strlen(uds_path) >= sizeof(addr.sun_path)) return ENAMETOOLONG;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return errno;
    strcpy(addr.sun_path, uds_path);
    int bound = bind(fd, (struct sockaddr *)&addr, sizeof(addr));
    if (bound < 0 || listen(fd, 4) < 0) {
        int error = errno;
        close(fd);
        if (bound == 0) unlink(uds_path);
        return error;
    }
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    ctx->listen_fd = fd;
    return 0;
}

/* Keep the lockfile itself permanently: unlinking it would split ownership. */
static int hp_owned_listen(keel_dev_ctx_t *ctx, const char *path) {
    char lock_path[sizeof(((struct sockaddr_un *)0)->sun_path) + sizeof(".lock")];
    struct stat st;
    if (!ctx) return EINVAL;
    memset(ctx, 0, sizeof(*ctx));
    ctx->listen_fd = ctx->client_fd = ctx->lock_fd = -1;
    ctx->next_slab_id = 1;
    ctx->owner_uid = geteuid();
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0 || page > KEEL_HP_BYTE_LIMIT) return EINVAL;
    ctx->page_size = (uint32_t)page;
    if (!path || !*path) return EINVAL;
    if (strlen(path) >= sizeof(((struct sockaddr_un *)0)->sun_path)) return ENAMETOOLONG;
    snprintf(lock_path, sizeof(lock_path), "%s.lock", path);
    int fd = open(lock_path, O_CREAT | O_RDWR | O_CLOEXEC, 0600);
    if (fd < 0) return errno;
    if (flock(fd, LOCK_EX | LOCK_NB) < 0) {
        int error = errno;
        close(fd);
        return error;
    }
    int error = 0;
    if (lstat(path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode))
            error = EADDRINUSE;
        else if (unlink(path) < 0)
            error = errno;
    } else if (errno != ENOENT)
        error = errno;
    if (!error) error = hp_listen(ctx, path);
    if (error)
        close(fd);
    else
        ctx->lock_fd = fd;
    return error;
}
int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path) {
    return hp_owned_listen(ctx, uds_path) == 0 ? 0 : -1;
}
static int hp_direct_busy(const keel_dev_ctx_t *ctx) {
    return ctx->direct_slot && atomic_load(&ctx->direct_slot->readers) != 0;
}

void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path) {
    if (!ctx) return;
    hp_drop_client_and_rollback(ctx);
    if (ctx->listen_fd >= 0) close(ctx->listen_fd);
    ctx->listen_fd = -1;
    if (ctx->lock_fd >= 0) {
        if (uds_path && uds_path[0]) unlink(uds_path);
        close(ctx->lock_fd);
        ctx->lock_fd = -1;
    }
    while (ctx->blocks) {
        struct hp_block *b = ctx->blocks;
        ctx->blocks = b->next;
        free(b);
    }
    while (ctx->exports) {
        struct hp_export *e = ctx->exports;
        ctx->exports = e->next;
        free(e);
    }
    if (ctx->direct_slot) {
        atomic_store(&ctx->direct_slot->entry, 0);
        // main is exiting. Leave active frames mapped until process exit.
        if (hp_direct_busy(ctx)) return;
    }
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i)
        hp_destroy_slab(ctx, &ctx->slabs[i]);
}

int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr) {
    if (!ctx || !name || !*name || !addr) return -1;
    if (!ctx->v2 && strlen(name) >= sizeof(((keel_hp_export_sym_t *)0)->name)) return -1;
    struct hp_export *e = malloc(sizeof(*e) + strlen(name) + 1);
    if (!e) return -1;
    strcpy(e->name, name);
    e->addr = addr;
    e->next = ctx->exports;
    ctx->exports = e;
    ctx->export_count++;
    return 0;
}

uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    struct hp_slot *slot = hp_slot(ctx, slot_idx, false);
    if (!slot) return 0;
    keel_hp_slab_t *slab = hp_find_slab(ctx, slot->legacy_slab);
    if (!slab || !slab->committed) return 0;
    atomic_fetch_add_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    return slab->slab_id;
}

int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    keel_hp_slab_t *slab = hp_find_slab(ctx, slab_id);
    if (!slab || ctx->v2) return -1;
    int32_t prev = atomic_fetch_sub_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    if (prev == 1 && slab->retired_pending && !hp_direct_busy(ctx)) {
        hp_destroy_slab(ctx, slab);
        return 1;
    }
    return 0;
}

uintptr_t keel_hp_slot_entry(const keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    struct hp_slot *slot = hp_slot((keel_dev_ctx_t *)ctx, slot_idx, false);
    return slot ? atomic_load_explicit(slot->cell, memory_order_acquire) : 0;
}

static bool hp_probe(size_t n, int flags) {
    void *p = mmap(NULL, n, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS | flags, -1, 0);
    if (p == MAP_FAILED) return false;
    bool ok = !mprotect(p, n, PROT_READ | PROT_WRITE);
    if (ok) {
        memset(p, 0, n);
        hp_flush(p, n);
        ok = !mprotect(p, n, PROT_READ | PROT_EXEC);
    }
    munmap(p, n);
    return ok;
}
static bool hp_string(const keel_hp_manifest_t *m, uint32_t off) {
    return off < m->pool_bytes && memchr(m->pool + off, 0, m->pool_bytes - off);
}
int keel_hp_init_v2(keel_dev_ctx_t *ctx, const char *path, const uint8_t cookie[16],
                    const keel_hp_manifest_t *m) {
    if (!cookie || hp_owned_listen(ctx, path)) return -1;
    ctx->v2 = 1;
    memcpy(ctx->cookie, cookie, 16);
    if (hp_probe(ctx->page_size, 0)) ctx->wx_mode = KEEL_HP_ANON_WX;
#ifdef MAP_JIT
    else if (hp_probe(ctx->page_size, MAP_JIT))
        ctx->wx_mode = KEEL_HP_MAP_JIT;
#endif
    ctx->manifest = m;
    if (!m) return 0;
    if (m->count && (!m->symbols || !m->pool)) goto invalid;
    for (uint32_t i = 0; i < m->count; i++) {
        const keel_hp_symbol_t *s = m->symbols + i;
        if (!hp_string(m, s->name) || !hp_string(m, s->module)) goto invalid;
        if (s->slot_id == UINT32_MAX) continue;
        struct hp_slot *slot = hp_slot(ctx, s->slot_id, true);
        if (!slot || slot->symbol || !s->cell) goto invalid;
        slot->symbol = s;
        slot->cell = s->cell;
    }
    return 0;
invalid:
    keel_hp_shutdown(ctx, path);
    return -1;
}
static uintptr_t hp_resolve(keel_dev_ctx_t *ctx, const char *name) {
    const keel_hp_manifest_t *m = ctx->manifest;
    if (m)
        for (uint32_t i = 0; i < m->count; i++) {
            const keel_hp_symbol_t *s = m->symbols + i;
            if (!strcmp(name, m->pool + s->name)) return s->address;
        }
    for (struct hp_export *e = ctx->exports; e; e = e->next)
        if (!strcmp(name, e->name)) return e->addr;
    uintptr_t address = (uintptr_t)dlsym(RTLD_DEFAULT, name);
    if (address) return address;

    /* A fully static musl executable has no dynamic symbol table for dlsym to
     * search.  Keep the standard allocator entries resolvable because they
     * are process-provided symbols, just like exports registered above. */
    if (!strcmp(name, "malloc")) return (uintptr_t)&malloc;
    if (!strcmp(name, "calloc")) return (uintptr_t)&calloc;
    if (!strcmp(name, "realloc")) return (uintptr_t)&realloc;
    if (!strcmp(name, "free")) return (uintptr_t)&free;
    return 0;
}
static int hp_reserve(keel_dev_ctx_t *ctx, const keel_hp_reserve_t *r, keel_hp_reservation_t *out) {
    if (!ctx->wx_mode) return KEEL_HP_UNSUPPORTED;
    if (!r->total_bytes || r->total_bytes % ctx->page_size || r->addr_hint % ctx->page_size)
        return KEEL_HP_INVALID;
    hp_rollback(ctx);
    if (r->total_bytes > KEEL_HP_BYTE_LIMIT - ctx->mapped_bytes || ctx->epoch >= KEEL_HP_MAX_SLABS)
        return KEEL_HP_BUDGET_EXCEEDED;
    int flags = MAP_PRIVATE | MAP_ANONYMOUS;
#ifdef MAP_JIT
    if (ctx->wx_mode == KEEL_HP_MAP_JIT) flags |= MAP_JIT;
#endif
    void *p = mmap((void *)(uintptr_t)r->addr_hint, r->total_bytes, PROT_NONE, flags, -1, 0);
    if (p == MAP_FAILED) return KEEL_HP_UNSUPPORTED;
    keel_hp_slab_t *s = &ctx->slabs[ctx->epoch];
    s->base = p;
    s->total_bytes = r->total_bytes;
    s->active = 1;
    out->base = (uintptr_t)p;
    out->slab_id = ctx->in_flight_slab_id = s->slab_id = ctx->next_slab_id++;
    return KEEL_HP_OK;
}

/* A process has one SDK registry. Publish immutable subscriptions only after
 * the Kova trampoline has initialized the closure storage. */
struct hp_subscription {
    struct hp_subscription *next;
    uint32_t opcode;
    keel_hp_callback_t run;
    max_align_t storage[];
};
static _Atomic(struct hp_subscription *) hp_callbacks;
static keel_dev_ctx_t hp_auto;
static keel_os_mutex_t hp_data_lock = KEEL_OS_MUTEX_INITIALIZER;
#define HP_DATA_LIMIT (1u << 20)
struct hp_buffer {
    char *data;
    uint32_t len;
};
static struct hp_buffer hp_globs, hp_restored;
struct hp_event {
    keel_dev_ctx_t *ctx;
    const keel_hp_pair_t *pairs;
    uint32_t count;
    const char *text;
    struct hp_buffer state;
};

void *kova_hp_callback_alloc(size_t bytes) {
    if (bytes > HP_DATA_LIMIT) return NULL;
    struct hp_subscription *s = calloc(1, sizeof(*s) + bytes);
    return s ? s->storage : NULL;
}
void kova_hp_subscribe(uint32_t opcode, keel_hp_callback_t run, void *closure) {
    if (!closure) return;
    struct hp_subscription *s = (void *)((char *)closure - offsetof(struct hp_subscription, storage));
    s->opcode = opcode;
    s->run = run;
    s->next = atomic_load(&hp_callbacks);
    while (!atomic_compare_exchange_weak(&hp_callbacks, &s->next, s)) {
    }
}
static void hp_dispatch(uint32_t op, struct hp_event *e) {
    for (struct hp_subscription *s = atomic_load(&hp_callbacks); s; s = s->next)
        if (s->opcode == op) s->run(s->storage, e);
}
uint64_t kova_hp_epoch(void) { return atomic_load_explicit(&hp_auto.epoch, memory_order_acquire); }
uint64_t kova_hp_event_epoch(void *event) {
    struct hp_event *e = event;
    return e->ctx ? atomic_load(&e->ctx->epoch) : 0;
}
uint32_t kova_hp_event_count(void *event) { return ((struct hp_event *)event)->count; }
const char *kova_hp_event_text(void *event, uint32_t index, bool module) {
    struct hp_event *e = event;
    if (e->text) return e->text;
    if (index >= e->count) return "";
    struct hp_slot *s = hp_slot(e->ctx, e->pairs[index].slot_id, false);
    if (!s || !s->symbol) return "";
    return e->ctx->manifest->pool + (module ? s->symbol->module : s->symbol->name);
}
static char *hp_extend(struct hp_buffer *b, size_t n) {
    if (!n || n > HP_DATA_LIMIT - b->len) return NULL;
    char *p = realloc(b->data, b->len + n);
    if (!p) return NULL;
    b->data = p;
    p += b->len;
    b->len += n;
    return p;
}
void kova_hp_watch(const char *pattern, size_t len) {
    if (!len || len >= HP_DATA_LIMIT || memchr(pattern, 0, len)) return;
    pthread_mutex_lock(keel_os_mutex_native(&hp_data_lock));
    char *p = hp_extend(&hp_globs, len + 1);
    if (p) {
        memcpy(p, pattern, len);
        p[len] = 0;
    }
    pthread_mutex_unlock(keel_os_mutex_native(&hp_data_lock));
}
bool kova_hp_state_put(void *event, const char *key, size_t len, const void *data, size_t bytes) {
    struct hp_event *e = event;
    if (!len || len > HP_DATA_LIMIT || bytes > HP_DATA_LIMIT) return false;
    uint32_t sizes[2] = {(uint32_t)len, (uint32_t)bytes};
    char *p = hp_extend(&e->state, 8 + len + bytes);
    if (!p) return false;
    memcpy(p, sizes, 8);
    memcpy(p + 8, key, len);
    if (bytes) memcpy(p + 8 + len, data, bytes);
    return true;
}
static bool hp_restore(void *buf, size_t n) {
    size_t pos = 0;
    while (pos < n) {
        uint32_t sizes[2];
        if (n - pos < 8) return false;
        memcpy(sizes, (char *)buf + pos, 8);
        pos += 8;
        if (!sizes[0] || sizes[0] > n - pos || sizes[1] > n - pos - sizes[0]) return false;
        pos += sizes[0] + sizes[1];
    }
    pthread_mutex_lock(keel_os_mutex_native(&hp_data_lock));
    free(hp_restored.data);
    hp_restored = (struct hp_buffer){buf, n};
    pthread_mutex_unlock(keel_os_mutex_native(&hp_data_lock));
    return true;
}
/* A NULL destination queries the size. Only a successful copy consumes it. */
int64_t kova_hp_state_take(const char *key, size_t len, void *data, size_t capacity) {
    pthread_mutex_lock(keel_os_mutex_native(&hp_data_lock));
    int64_t result = -1;
    for (size_t i = 0; i < hp_restored.len;) {
        uint32_t sizes[2];
        char *p = hp_restored.data + i;
        memcpy(sizes, p, 8);
        size_t record = 8 + sizes[0] + sizes[1];
        if (len == sizes[0] && !memcmp(key, p + 8, len)) {
            result = sizes[1];
            if (data && capacity >= sizes[1]) {
                memcpy(data, p + 8 + len, sizes[1]);
                hp_restored.len -= record;
                memmove(p, p + record, hp_restored.len - i);
            }
            break;
        }
        i += record;
    }
    pthread_mutex_unlock(keel_os_mutex_native(&hp_data_lock));
    return result;
}

/* A late callback owns its private sink until it exits. Never cancel user
 * code or let a timed-out writer access the socket or its next response. */
static atomic_bool hp_preparing;
struct hp_job {
    keel_os_mutex_t lock;
    keel_os_cond_t done;
    bool finished, abandoned;
    struct hp_event event;
};
static void hp_job_free(struct hp_job *j) {
    pthread_mutex_destroy(keel_os_mutex_native(&j->lock));
    pthread_cond_destroy(keel_os_cond_native(&j->done));
    free(j->event.state.data);
    free(j);
    atomic_store(&hp_preparing, false);
}
static void *hp_prepare_worker(void *arg) {
    struct hp_job *j = arg;
    hp_dispatch(KEEL_HP_OP_PREPARE_RESTART, &j->event);
    pthread_mutex_lock(keel_os_mutex_native(&j->lock));
    j->finished = true;
    bool abandoned = j->abandoned;
    pthread_cond_signal(keel_os_cond_native(&j->done));
    pthread_mutex_unlock(keel_os_mutex_native(&j->lock));
    if (abandoned) hp_job_free(j);
    return NULL;
}
static int hp_prepare(void **out, uint32_t *len) {
    if (atomic_exchange(&hp_preparing, true)) return KEEL_HP_TIMEOUT;
    struct timespec until;
    clock_gettime(CLOCK_REALTIME, &until);
    until.tv_nsec += 200000000;
    if (until.tv_nsec >= 1000000000) {
        until.tv_sec++;
        until.tv_nsec -= 1000000000;
    }
    struct hp_job *j = calloc(1, sizeof(*j));
    if (!j) {
        atomic_store(&hp_preparing, false);
        return KEEL_HP_INVALID;
    }
    pthread_mutex_init(keel_os_mutex_native(&j->lock), NULL);
    pthread_cond_init(keel_os_cond_native(&j->done), NULL);
    pthread_t t;
    if (pthread_create(&t, NULL, hp_prepare_worker, j)) {
        hp_job_free(j);
        return KEEL_HP_INVALID;
    }
    pthread_detach(t);
    pthread_mutex_lock(keel_os_mutex_native(&j->lock));
    while (!j->finished && !pthread_cond_timedwait(keel_os_cond_native(&j->done),
                                                   keel_os_mutex_native(&j->lock), &until)) {
    }
    bool finished = j->finished;
    j->abandoned = !finished;
    pthread_mutex_unlock(keel_os_mutex_native(&j->lock));
    if (!finished) return KEEL_HP_TIMEOUT;
    *len = j->event.state.len;
    *out = j->event.state.data;
    j->event.state.data = NULL;
    hp_job_free(j);
    return KEEL_HP_OK;
}

_Static_assert(sizeof(keel_hp_msg_hdr_t) == 12 && sizeof(keel_hp_reply_t) == 16, "KHP2 framing");
_Static_assert(sizeof(keel_hp_batch_t) == 24 && sizeof(keel_hp_seg_desc_t) == 24 &&
                   sizeof(keel_hp_pair_t) == 16,
               "KHP2 commit layout");

static int hp_commit(keel_dev_ctx_t *ctx, const keel_hp_batch_t *b, size_t len, uint64_t *epoch) {
    if (len < sizeof(*b) || !b->transaction || !b->count || b->reserved || !b->segments ||
        b->segments > KEEL_HP_MAX_SEGS)
        return KEEL_HP_INVALID;
    for (size_t i = 0; i < ctx->epoch; i++) {
        const keel_hp_slab_t *old = ctx->slabs + i;
        if (old->transaction == b->transaction) {
            /* An ACK can be replayed only for the identical request. The
             * immutable RX/RO mapping already holds the bulk of the bytes. */
            if (len != old->meta_bytes + old->total_bytes || memcmp(b, old->batch_meta, old->meta_bytes) ||
                memcmp((const char *)b + old->meta_bytes, old->base, old->total_bytes))
                return KEEL_HP_INVALID;
            *epoch = old->epoch;
            return KEEL_HP_OK;
        }
    }
    keel_hp_slab_t *s = hp_find_slab(ctx, b->slab_id);
    if (!s || s->committed || s->slab_id != ctx->in_flight_slab_id) return KEEL_HP_INVALID;
    const keel_hp_seg_desc_t *seg = (const void *)(b + 1);
    size_t meta = sizeof(*b) + sizeof(*seg) * b->segments;
    if (len < meta || len < s->total_bytes || len - s->total_bytes > (1u << 20) ||
        b->count > (len - meta) / sizeof(keel_hp_pair_t) ||
        len - meta - b->count * sizeof(keel_hp_pair_t) != s->total_bytes)
        return KEEL_HP_INVALID;
    const keel_hp_pair_t *pairs = (const void *)(seg + b->segments);
    size_t offset = 0;
    for (uint32_t i = 0; i < b->segments; i++) {
        if (seg[i].page_offset != offset || !seg[i].page_bytes || seg[i].page_bytes % ctx->page_size ||
            seg[i].page_bytes > s->total_bytes - offset || seg[i].pad ||
            (seg[i].prot_kind != KEEL_HP_PROT_RX && seg[i].prot_kind != KEEL_HP_PROT_RO))
            return KEEL_HP_INVALID;
        offset += seg[i].page_bytes;
    }
    if (offset != s->total_bytes) return KEEL_HP_INVALID;
    for (uint32_t i = 0; i < b->count; i++) {
        uint64_t off = pairs[i].entry - (uintptr_t)s->base;
        bool rx = false;
        for (uint32_t j = 0; j < b->segments; j++)
            if (seg[j].prot_kind == KEEL_HP_PROT_RX && off - seg[j].page_offset < seg[j].page_bytes)
                rx = true;
#ifdef __aarch64__
        if (off % 4) return KEEL_HP_INVALID;
#endif
        if (!rx || pairs[i].reserved || pairs[i].slot_id == UINT32_MAX) return KEEL_HP_INVALID;

        struct hp_slot *slot = hp_slot(ctx, pairs[i].slot_id, !ctx->manifest);
        if (!slot || slot->staged_slab == b->slab_id || (ctx->manifest && !slot->symbol))
            return KEEL_HP_INVALID;
        slot->staged_slab = b->slab_id;
    }
    if (mprotect(s->base, s->total_bytes, PROT_READ | PROT_WRITE)) return KEEL_HP_UNSUPPORTED;
    memcpy(s->base, pairs + b->count, s->total_bytes);
    for (uint32_t i = 0; i < b->segments; i++) {
        char *p = (char *)s->base + seg[i].page_offset;
        bool rx = seg[i].prot_kind == KEEL_HP_PROT_RX;
        if (rx) hp_flush(p, seg[i].page_bytes);
        if (mprotect(p, seg[i].page_bytes, PROT_READ | (rx ? PROT_EXEC : 0))) return KEEL_HP_UNSUPPORTED;
    }
    s->meta_bytes = len - s->total_bytes;
    s->batch_meta = malloc(s->meta_bytes);
    if (!s->batch_meta) return KEEL_HP_UNSUPPORTED;
    memcpy(s->batch_meta, b, s->meta_bytes);
    /* No fallible operations after this point. A reader acquiring the new
     * epoch sees every replacement. Individual trampolines load one cell. */
    for (uint32_t i = 0; i < b->count; i++) {
        struct hp_slot *slot = hp_slot(ctx, pairs[i].slot_id, false);
        atomic_store_explicit(slot->cell, pairs[i].entry, memory_order_release);
    }
    s->transaction = b->transaction;
    s->committed = 1;
    ctx->mapped_bytes += s->total_bytes;
    ctx->in_flight_slab_id = 0;
    *epoch = s->epoch = atomic_fetch_add_explicit(&ctx->epoch, 1, memory_order_release) + 1;
    struct hp_event event = {.ctx = ctx, .pairs = pairs, .count = b->count};
    hp_dispatch(KEEL_HP_OP_COMMIT_BATCH, &event);
    return KEEL_HP_OK;
}

static int hp_v2(keel_dev_ctx_t *ctx, keel_hp_msg_hdr_t hdr) {
    size_t n = hdr.payload_len;
    int fd = ctx->client_fd;
    if (hdr.magic != KEEL_HP_MAGIC_V2 || hdr.reserved ||
        (!ctx->authenticated && (hdr.opcode != KEEL_HP_OP_HELLO || n != 16)) ||
        n > (hdr.opcode == KEEL_HP_OP_COMMIT_BATCH ? KEEL_HP_BYTE_LIMIT + (1u << 20) : 1u << 20))
        return hp_drop_client_and_rollback(ctx);
    void *buf = malloc(n + 1);
    if (!buf || keel_hp_recv_all(fd, buf, n) < 0) {
        free(buf);
        return hp_drop_client_and_rollback(ctx);
    }
    keel_hp_reply_t r = {KEEL_HP_INVALID, 0, ctx->epoch};
    keel_hp_hello_t hello = {ctx->page_size, ctx->wx_mode, (uintptr_t)&keel_hp_init_v2};
    keel_hp_reservation_t reservation = {0};
    void *out = NULL, *owned = NULL;
    switch (hdr.opcode) {
    case KEEL_HP_OP_HELLO: {
        unsigned diff = 0;
        if (n != 16) break;
        for (unsigned i = 0; i < 16; i++)
            diff |= ctx->cookie[i] ^ ((uint8_t *)buf)[i];
        ctx->authenticated = !diff;
        if (diff) {
            r.status = KEEL_HP_UNAUTHORIZED;
            break;
        }
        out = &hello;
        r.payload_len = sizeof hello;
        r.status = 0;
        break;
    }
    case KEEL_HP_OP_RESOLVE_SYMBOLS: {
        if (!n || ((char *)buf)[n - 1]) break;
        uint64_t *values = owned = malloc(n * sizeof(uint64_t));
        if (!values) break;
        for (char *p = buf; p < (char *)buf + n; p += strlen(p) + 1) {
            if (!*p) break;
            *values++ = hp_resolve(ctx, p);
            if (p + strlen(p) + 1 == (char *)buf + n) {
                out = owned;
                r.payload_len = (char *)values - (char *)owned;
                r.status = 0;
            }
        }
        break;
    }
    case KEEL_HP_OP_RESERVE_SLAB:
        if (n == sizeof(keel_hp_reserve_t)) {
            r.status = hp_reserve(ctx, buf, &reservation);
            if (!r.status) {
                out = &reservation;
                r.payload_len = sizeof reservation;
            }
        }
        break;
    case KEEL_HP_OP_COMMIT_BATCH:
        r.status = hp_commit(ctx, buf, n, &r.epoch);
        if (r.status) hp_rollback(ctx);
        break;
    case KEEL_HP_OP_RELOAD_STATUS:
    case KEEL_HP_OP_ASSET_CHANGED:
        if (n && memchr(buf, 0, n) == (char *)buf + n - 1) {
            struct hp_event event = {.ctx = ctx, .text = buf};
            hp_dispatch(hdr.opcode, &event);
            r.status = 0;
        }
        break;
    case KEEL_HP_OP_WATCH_ASSETS:
        if (n) break;
        pthread_mutex_lock(keel_os_mutex_native(&hp_data_lock));
        if (!hp_globs.len || (owned = malloc(hp_globs.len))) {
            if (owned) memcpy(owned, hp_globs.data, hp_globs.len);
            r.payload_len = hp_globs.len;
            out = owned;
            r.status = 0;
        }
        pthread_mutex_unlock(keel_os_mutex_native(&hp_data_lock));
        break;
    case KEEL_HP_OP_PREPARE_RESTART:
        if (!n) {
            r.status = hp_prepare(&owned, &r.payload_len);
            out = owned;
        }
        break;
    case KEEL_HP_OP_RESTORE_STATE:
        if (hp_restore(buf, n)) {
            buf = NULL;
            r.status = 0;
        }
        break;
    default:
        break;
    }
    free(buf);
    int failed = keel_hp_send_all(fd, &r, sizeof r) < 0 ||
                 (r.payload_len && keel_hp_send_all(fd, out, r.payload_len) < 0);
    free(owned);
    if (failed || !ctx->authenticated) return hp_drop_client_and_rollback(ctx);
    return 1;
}

static int hp_handle_client_msg(keel_dev_ctx_t *ctx) {
    keel_hp_msg_hdr_t hdr;
    if (keel_hp_recv_all(ctx->client_fd, &hdr, sizeof(hdr)) < 0) return hp_drop_client_and_rollback(ctx);
    if (ctx->v2) return hp_v2(ctx, hdr);
    if (hdr.magic != KEEL_HP_MAGIC) return hp_drop_client_and_rollback(ctx);
    if (hdr.opcode == KEEL_HP_OP_QUERY_SYMBOLS) {
        if (hdr.payload_len || keel_hp_send_all(ctx->client_fd, &ctx->export_count, 4) < 0)
            return hp_drop_client_and_rollback(ctx);
        for (struct hp_export *e = ctx->exports; e; e = e->next) {
            keel_hp_export_sym_t wire = {.addr = e->addr};
            strcpy(wire.name, e->name);
            if (keel_hp_send_all(ctx->client_fd, &wire, sizeof(wire)) < 0)
                return hp_drop_client_and_rollback(ctx);
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RESERVE_SLAB) {
        struct {
            uint64_t total_bytes;
            uint64_t page_size;
            uint64_t addr_hint;
        } req;
        struct {
            uint32_t status;
            uint32_t slab_id;
            uint64_t remote_base;
        } resp = {1, 0, 0};
        if (hdr.payload_len != sizeof(req) || keel_hp_recv_all(ctx->client_fd, &req, sizeof(req)) < 0)
            return hp_drop_client_and_rollback(ctx);
        size_t pg = ctx->page_size;
        if (req.page_size != pg || req.total_bytes == 0 || req.total_bytes > 67108864u) {
            (void)keel_hp_send_all(ctx->client_fd, &resp, sizeof(resp));
            return 1;
        }
        size_t total = ((size_t)req.total_bytes + pg - 1u) & ~(pg - 1u);
        hp_rollback(ctx);
        keel_hp_slab_t *slot = NULL;
        for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
            if (!ctx->slabs[i].active) {
                slot = &ctx->slabs[i];
                break;
            }
        }
        void *mem = slot ? mmap((void *)(uintptr_t)req.addr_hint, total, PROT_NONE,
                                MAP_PRIVATE | MAP_ANONYMOUS, -1, 0)
                         : MAP_FAILED;
        if (mem != MAP_FAILED && slot) {
            memset(slot, 0, sizeof(*slot));
            slot->slab_id = ctx->next_slab_id++;
            slot->active = 1;
            slot->base = mem;
            slot->total_bytes = total;
            ctx->in_flight_slab_id = slot->slab_id;
            resp.status = 0;
            resp.slab_id = slot->slab_id;
            resp.remote_base = (uint64_t)(uintptr_t)mem;
        }
        if (keel_hp_send_all(ctx->client_fd, &resp, sizeof(resp)) < 0)
            return hp_drop_client_and_rollback(ctx);
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_COMMIT_SLAB) {
        struct {
            uint32_t slab_id;
            uint32_t slot_index;
            uint64_t entry_addr;
            uint64_t eh_frame_addr;
            uint64_t eh_frame_size;
            uint32_t num_segs;
            uint32_t pad;
        } meta;
        keel_hp_seg_desc_t segs[KEEL_HP_MAX_SEGS];
        int entry_exec_ok = 0;
        int eh_frame_ok = 0;
        struct {
            uint32_t status;
            uint32_t pad;
            uint64_t active_epoch;
        } ack;

        if (hdr.reserved != 0 || hdr.payload_len < sizeof(meta) ||
            keel_hp_recv_all(ctx->client_fd, &meta, sizeof(meta)) < 0 || meta.pad != 0 ||
            meta.num_segs == 0 || meta.num_segs > KEEL_HP_MAX_SEGS ||
            meta.num_segs > (UINT32_MAX - sizeof(meta)) / sizeof(keel_hp_seg_desc_t) ||
            (meta.eh_frame_addr == 0) != (meta.eh_frame_size == 0))
            return hp_drop_client_and_rollback(ctx);
        size_t segs_bytes = (size_t)meta.num_segs * sizeof(keel_hp_seg_desc_t);
        size_t prefix_bytes = sizeof(meta) + segs_bytes;
        if ((uint64_t)hdr.payload_len < (uint64_t)prefix_bytes ||
            keel_hp_recv_all(ctx->client_fd, segs, segs_bytes) < 0)
            return hp_drop_client_and_rollback(ctx);
        keel_hp_slab_t *slab = hp_find_slab(ctx, meta.slab_id);
        if (!slab || slab->committed || meta.slab_id != ctx->in_flight_slab_id ||
            (ctx->direct_slot && meta.slot_index != ctx->direct_index) ||
            (uint64_t)slab->total_bytes > (uint64_t)UINT32_MAX - (uint64_t)prefix_bytes ||
            (uint64_t)hdr.payload_len != (uint64_t)prefix_bytes + (uint64_t)slab->total_bytes)
            return hp_drop_client_and_rollback(ctx);
        eh_frame_ok = (meta.eh_frame_addr == 0 && meta.eh_frame_size == 0);
        size_t expected_offset = 0;
        for (uint32_t i = 0; i < meta.num_segs; ++i) {
            uint64_t seg_base;
            if (segs[i].page_offset != expected_offset || segs[i].page_bytes == 0 ||
                segs[i].page_bytes % ctx->page_size != 0 ||
                segs[i].page_bytes > slab->total_bytes - expected_offset || segs[i].pad != 0 ||
                (segs[i].prot_kind != KEEL_HP_PROT_RO && segs[i].prot_kind != KEEL_HP_PROT_RW &&
                 segs[i].prot_kind != KEEL_HP_PROT_RX))
                return hp_drop_client_and_rollback(ctx);
            expected_offset += (size_t)segs[i].page_bytes;
            seg_base = (uint64_t)(uintptr_t)((char *)slab->base + segs[i].page_offset);
            if (segs[i].prot_kind == KEEL_HP_PROT_RX && meta.entry_addr >= seg_base &&
                meta.entry_addr - seg_base < segs[i].page_bytes)
                entry_exec_ok = 1;
            if (meta.eh_frame_size != 0 && meta.eh_frame_addr >= seg_base &&
                meta.eh_frame_addr - seg_base < segs[i].page_bytes &&
                meta.eh_frame_size <= segs[i].page_bytes - (meta.eh_frame_addr - seg_base))
                eh_frame_ok = 1;
        }
        if (expected_offset != slab->total_bytes || !entry_exec_ok || !eh_frame_ok)
            return hp_drop_client_and_rollback(ctx);
        struct hp_slot *target = hp_slot(ctx, meta.slot_index, true);
        if (!target || mprotect(slab->base, slab->total_bytes, PROT_READ | PROT_WRITE) != 0 ||
            keel_hp_recv_all(ctx->client_fd, slab->base, slab->total_bytes) < 0)
            return hp_drop_client_and_rollback(ctx);
        for (uint32_t i = 0; i < meta.num_segs; ++i) {
            /* Strict W^X: never combine PROT_WRITE and PROT_EXEC. */
            int prot = (segs[i].prot_kind == KEEL_HP_PROT_RW)   ? (PROT_READ | PROT_WRITE)
                       : (segs[i].prot_kind == KEEL_HP_PROT_RX) ? (PROT_READ | PROT_EXEC)
                                                                : PROT_READ;
            char *seg_ptr = (char *)slab->base + segs[i].page_offset;
            if (segs[i].prot_kind == KEEL_HP_PROT_RX) hp_flush(seg_ptr, (size_t)segs[i].page_bytes);
            if (mprotect(seg_ptr, (size_t)segs[i].page_bytes, prot) != 0)
                return hp_drop_client_and_rollback(ctx);
        }
        slab->eh_frame_addr = (uintptr_t)meta.eh_frame_addr;
        slab->eh_frame_size = (size_t)meta.eh_frame_size;
        hp_toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 1);
        atomic_store_explicit(&slab->scc_refcount, 1, memory_order_release);
        slab->committed = 1;
        ctx->in_flight_slab_id = 0;

        uint32_t old_sid = target->legacy_slab;
        target->legacy_slab = slab->slab_id;
        atomic_store_explicit(target->cell, (uintptr_t)meta.entry_addr, memory_order_release);
        // Publish before testing for quiescence. A locked reader increment
        // followed by its slot load either covers the old slab or sees the new one.
        if (ctx->direct_slot) atomic_store(&ctx->direct_slot->entry, (uintptr_t)meta.entry_addr);
        ack.active_epoch = atomic_fetch_add_explicit(&ctx->epoch, 1, memory_order_acq_rel) + 1;
        if (old_sid != 0 && old_sid != slab->slab_id) {
            keel_hp_slab_t *old_slab = hp_find_slab(ctx, old_sid);
            if (old_slab) {
                old_slab->retired_pending = 1;
                (void)keel_hp_release_slab_scc(ctx, old_sid);
            }
        }
        ack.status = 0;
        ack.pad = 0;
        if (keel_hp_send_all(ctx->client_fd, &ack, sizeof(ack)) < 0) return hp_drop_client_and_rollback(ctx);
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RETIRE_SLAB) {
        uint32_t sid = 0;
        uint32_t rc = 1;
        keel_hp_slab_t *slab;
        if (hdr.payload_len != sizeof(sid) || keel_hp_recv_all(ctx->client_fd, &sid, sizeof(sid)) < 0)
            return hp_drop_client_and_rollback(ctx);
        slab = hp_find_slab(ctx, sid);
        if (slab && !hp_direct_busy(ctx) &&
            atomic_load_explicit(&slab->scc_refcount, memory_order_acquire) == 0) {
            hp_destroy_slab(ctx, slab);
            rc = 0;
        }
        (void)keel_hp_send_all(ctx->client_fd, &rc, sizeof(rc));
        return 1;
    }
    return hp_drop_client_and_rollback(ctx);
}

int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms) {
    if (!ctx || ctx->listen_fd < 0) return -1;
    struct pollfd pfds[2] = {{.fd = ctx->listen_fd, .events = POLLIN},
                             {.fd = ctx->client_fd, .events = POLLIN}};
    if (poll(pfds, 2, timeout_ms) <= 0) return 0;
    if (pfds[1].revents & (POLLIN | POLLHUP | POLLERR)) return hp_handle_client_msg(ctx);
    if (!(pfds[0].revents & POLLIN)) return 0;
    int cfd = accept(ctx->listen_fd, NULL, NULL);
    if (cfd < 0) return 0;
    struct timeval timeout = {.tv_sec = 2};
    uid_t uid;
#if defined(__linux__)
    struct ucred peer;
    socklen_t size = sizeof(peer);
    if (getsockopt(cfd, SOL_SOCKET, SO_PEERCRED, &peer, &size) != 0) {
        close(cfd);
        return 0;
    }
    uid = peer.uid;
#else
    gid_t gid;
    if (getpeereid(cfd, &uid, &gid) != 0) {
        close(cfd);
        return 0;
    }
#endif
#ifdef SO_NOSIGPIPE
    int yes = 1;
    if (setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof yes)) {
        close(cfd);
        return 0;
    }
#endif
    if (uid != ctx->owner_uid || fcntl(cfd, F_SETFD, FD_CLOEXEC) < 0 ||
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout) ||
        setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout)) {
        close(cfd);
        return 0;
    }
    hp_drop_client_and_rollback(ctx);
    ctx->client_fd = cfd;
    return 0;
}

#if defined(__linux__) && defined(__x86_64__)
_Static_assert(offsetof(keel_hp_direct_slot_t, readers) == 8, "Direct slot ABI");
_Static_assert(sizeof(keel_cleanup_node_t) == 32 && _Alignof(keel_cleanup_node_t) <= 16,
               "Direct cleanup ABI");

static void hp_release_reader(void *arg, keel_cleanup_reason_t reason) {
    (void)reason;
    keel_hp_direct_slot_t *slot = arg;
    atomic_fetch_sub(&slot->readers, 1);
}

void keel_hp_direct_push_reader(keel_cleanup_node_t *node, keel_hp_direct_slot_t *slot) {
    keel_cleanup_push(node, KEEL_CLEANUP_KIND_DEFER, hp_release_reader, slot);
}

void keel_hp_direct_pop_reader(keel_cleanup_node_t *node) {
    bool armed = node->armed;
    keel_cleanup_pop(node);
    if (armed) hp_release_reader(node->ctx, KEEL_CLEANUP_NORMAL);
}
static keel_dev_ctx_t hp_direct_ctx;
static pthread_t hp_direct_thread;
static atomic_bool hp_direct_running;
static char hp_direct_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
static void *hp_direct_poll(void *arg) {
    keel_dev_ctx_t *ctx = arg;
    while (atomic_load(&hp_direct_running)) {
        keel_hp_poll_once(ctx, 25);
        if (hp_direct_busy(ctx)) continue;
        for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
            keel_hp_slab_t *slab = &ctx->slabs[i];
            if (slab->retired_pending && atomic_load(&slab->scc_refcount) == 0) hp_destroy_slab(ctx, slab);
        }
    }
    return NULL;
}

int keel_hp_direct_start(keel_hp_direct_slot_t *slot, const char *path, uint32_t index,
                         const keel_hp_export_sym_t *exports) {
    keel_dev_ctx_t *ctx = &hp_direct_ctx;
    const char *configured = getenv("KEEL_HOTPATCH_SOCKET");
    if (configured && *configured) path = configured;
    int error = atomic_load(&hp_direct_running) ? EALREADY : hp_owned_listen(ctx, path);
    if (error == 0) {
        strcpy(hp_direct_path, path);
        ctx->direct_slot = slot;
        ctx->direct_index = index;
        for (uint32_t i = 0; i < 64 && exports[i].name[0]; ++i)
            if (keel_hp_register_export(ctx, exports[i].name, exports[i].addr)) {
                keel_hp_shutdown(ctx, path);
                return EXIT_FAILURE;
            }
        atomic_store(&hp_direct_running, 1);
        error = pthread_create(&hp_direct_thread, NULL, hp_direct_poll, ctx);
        if (error == 0) return 0;
        atomic_store(&hp_direct_running, 0);
        keel_hp_shutdown(ctx, hp_direct_path);
    }
    fprintf(stderr, "hotpatch: starting listener at '%s' failed: %s\n", path ? path : "", strerror(error));
    return EXIT_FAILURE;
}

void keel_hp_direct_stop(void) {
    if (!atomic_exchange(&hp_direct_running, 0)) return;
    pthread_join(hp_direct_thread, NULL);
    keel_hp_shutdown(&hp_direct_ctx, hp_direct_path);
}
#endif

/* Overridden by the strong definition in a --hot-reload object. */
__attribute__((weak)) const keel_hp_manifest_t __kova_hp_manifest_v2 = {0};
static pthread_t hp_listener;
static atomic_bool hp_running;
static char hp_path[sizeof(((struct sockaddr_un *)0)->sun_path)];
static void *hp_run(void *arg) {
    while (atomic_load(&hp_running))
        keel_hp_poll_once(arg, 25);
    return NULL;
}
static void hp_stop(void) {
    if (!atomic_exchange(&hp_running, false)) return;
    pthread_join(hp_listener, NULL);
    /* Other threads (including the one calling exit) can still have frames
     * in committed code. The OS will release those mappings at process exit. */
    for (size_t i = 0; i < hp_auto.epoch; i++)
        hp_auto.slabs[i].active = 0;
    keel_hp_shutdown(&hp_auto, hp_path);
}
static int hp_hex(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
static int hp_ready_fd(void) {
    const char *s = getenv("KOVA_HOTPATCH_READY_FD");
    if (!s || !*s) return -1;
    char *end;
    long fd = strtol(s, &end, 10);
    return *end || fd < 0 || fd > INT_MAX ? -1 : (int)fd;
}
static bool hp_enabled(void) { return atomic_load(&hp_running); }

/* The SDK references this archive member only in development code. A
 * generated dispatch object provides a strong manifest, unlike the v1 host
 * and the ordinary SDK tests. Bind the SDK gate before main runs. */
static const keel_hp_manifest_t *volatile hp_program = &__kova_hp_manifest_v2;
__attribute__((constructor)) static void hp_dispatch_boot(void) {
    if (hp_program->count) kova_hp_auto_bootstrap();
}

void kova_hp_auto_bootstrap(void) {
    const char *path = getenv("KOVA_HOTPATCH_SOCK"), *token = getenv("KOVA_HOTPATCH_COOKIE");
    if (!path || !token || atomic_load(&hp_running)) return;
    int ready = hp_ready_fd();
    uint8_t cookie[16] = {0};
    bool valid = *path && strlen(path) < sizeof hp_path && strlen(token) == 32;
    for (int i = 0; valid && i < 16; i++) {
        int a = hp_hex(token[i * 2]), b = hp_hex(token[i * 2 + 1]);
        if (a < 0 || b < 0)
            valid = false;
        else
            cookie[i] = (uint8_t)(16 * a + b);
    }
    if (valid) strcpy(hp_path, path);
    unsetenv("KOVA_HOTPATCH_SOCK");
    unsetenv("KOVA_HOTPATCH_COOKIE");
    unsetenv("KOVA_HOTPATCH_READY_FD");
    if (valid && !keel_hp_init_v2(&hp_auto, hp_path, cookie, hp_program)) {
        const keel_hp_manifest_t *m = hp_auto.manifest;
        for (uint32_t i = 0; i < m->count; ++i) {
            const keel_hp_symbol_t *s = m->symbols + i;
            if (s->cell && !strcmp(m->pool + s->name, "keel_fn_std_dev_hotreload__is_enabled"))
                atomic_store(s->cell, (uintptr_t)hp_enabled);
        }
        atomic_store(&hp_running, true);
        if (atexit(hp_stop) || pthread_create(&hp_listener, NULL, hp_run, &hp_auto)) {
            atomic_store(&hp_running, false);
            keel_hp_shutdown(&hp_auto, hp_path);
        } else {
            if (ready >= 0)
                while (write(ready, "1", 1) < 0 && errno == EINTR) {
                }
        }
    }
    if (ready >= 0) close(ready);
}

#endif /* _WIN32 */

int32_t keel_rt_hotpatch_object_uds(const char *object_path, const char *uds_socket_path,
                                    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
                                    uint64_t *out_entry_addr, uint64_t *out_epoch, char *err_buf,
                                    size_t err_cap) {
    return keel_hp_relocate_object_uds(object_path, uds_socket_path, entry_symbol, slot_index, addr_hint,
                                       out_entry_addr, out_epoch, err_buf, err_cap);
}
