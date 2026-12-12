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
#if defined(__linux__)
#include <fcntl.h>
#include <pthread.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/time.h>
#include "keel/runtime/rt_core.h"
#endif

#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak)) extern void __register_frame(const void *begin);
__attribute__((weak)) extern void __deregister_frame(const void *begin);
#endif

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
    if (!slab || !slab->active) return;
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
    ctx->client_fd = -1;
    return -1;
}
static int hp_listen(keel_dev_ctx_t *ctx, const char *uds_path) {
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    if (!ctx || !uds_path || !uds_path[0]) return EINVAL;
    memset(ctx, 0, sizeof(*ctx));
    ctx->listen_fd = ctx->client_fd = -1;
    ctx->next_slab_id = 1;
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
    ctx->listen_fd = fd;
    return 0;
}

int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path) {
    if (ctx && uds_path && strlen(uds_path) < sizeof(((struct sockaddr_un *)0)->sun_path)) unlink(uds_path);
    return hp_listen(ctx, uds_path) == 0 ? 0 : -1;
}
static int hp_direct_busy(const keel_dev_ctx_t *ctx) {
    return ctx->direct_slot && atomic_load(&ctx->direct_slot->readers) != 0;
}

void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path) {
    if (!ctx) return;
    hp_drop_client_and_rollback(ctx);
    if (ctx->listen_fd >= 0) close(ctx->listen_fd);
    ctx->listen_fd = -1;
    if (uds_path && uds_path[0]) unlink(uds_path);
    if (ctx->direct_slot) {
        atomic_store(&ctx->direct_slot->entry, 0);
        // main is exiting. Leave active frames mapped until process exit.
        if (hp_direct_busy(ctx)) return;
    }
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) hp_destroy_slab(ctx, &ctx->slabs[i]);
}

int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr) {
    if (!ctx || !name || !name[0] || addr == 0 || ctx->export_count >= KEEL_HP_MAX_EXPORTS) return -1;
    keel_hp_export_sym_t *s = &ctx->exports[ctx->export_count];
    size_t len = strlen(name);
    if (len >= sizeof(s->name)) return -1;
    memset(s, 0, sizeof(*s));
    memcpy(s->name, name, len);
    s->addr = (uint64_t)addr;
    ++ctx->export_count;
    return 0;
}

uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    if (!ctx || slot_idx >= KEEL_HP_MAX_FN_SLOTS) return 0;
    keel_hp_slab_t *slab = hp_find_slab(ctx, ctx->slot_slab_id[slot_idx]);
    if (!slab || !slab->committed) return 0;
    atomic_fetch_add_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    return slab->slab_id;
}

int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    keel_hp_slab_t *slab = hp_find_slab(ctx, slab_id);
    if (!slab) return -1;
    int32_t prev = atomic_fetch_sub_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    if (prev == 1 && slab->retired_pending && !hp_direct_busy(ctx)) {
        hp_destroy_slab(ctx, slab);
        return 1;
    }
    return 0;
}

uintptr_t keel_hp_slot_entry(const keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    if (!ctx || slot_idx >= KEEL_HP_MAX_FN_SLOTS) return 0;
    return atomic_load_explicit(&ctx->fn_slots[slot_idx], memory_order_acquire);
}
static int hp_handle_client_msg(keel_dev_ctx_t *ctx) {
    keel_hp_msg_hdr_t hdr;
    if (keel_hp_recv_all(ctx->client_fd, &hdr, sizeof(hdr)) < 0 || hdr.magic != KEEL_HP_MAGIC)
        return hp_drop_client_and_rollback(ctx);
    if (hdr.opcode == KEEL_HP_OP_QUERY_SYMBOLS) {
        uint32_t count = ctx->export_count;
        if (hdr.payload_len != 0 ||
            keel_hp_send_all(ctx->client_fd, &count, sizeof(count)) < 0 ||
            (count > 0 && keel_hp_send_all(ctx->client_fd, ctx->exports,
                                         count * sizeof(keel_hp_export_sym_t)) < 0))
            return hp_drop_client_and_rollback(ctx);
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RESERVE_SLAB) {
        struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } req;
        struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } resp = {1, 0, 0};
        if (hdr.payload_len != sizeof(req) ||
            keel_hp_recv_all(ctx->client_fd, &req, sizeof(req)) < 0)
            return hp_drop_client_and_rollback(ctx);
        size_t pg = (size_t)(req.page_size ? req.page_size : 4096u);
        if ((pg & (pg - 1u)) != 0 || req.total_bytes == 0 || req.total_bytes > 67108864u) {
            (void)keel_hp_send_all(ctx->client_fd, &resp, sizeof(resp));
            return 1;
        }
        size_t total = ((size_t)req.total_bytes + pg - 1u) & ~(pg - 1u);
        hp_rollback(ctx);
        keel_hp_slab_t *slot = NULL;
        for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
            if (!ctx->slabs[i].active) { slot = &ctx->slabs[i]; break; }
        }
        void *mem = slot ? mmap((void *)(uintptr_t)req.addr_hint, total, PROT_NONE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0) : MAP_FAILED;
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
        struct { uint32_t status; uint32_t pad; uint64_t active_epoch; } ack;

        if (keel_hp_recv_all(ctx->client_fd, &meta, sizeof(meta)) < 0 ||
            meta.num_segs == 0 || meta.num_segs > KEEL_HP_MAX_SEGS ||
            keel_hp_recv_all(ctx->client_fd, segs, meta.num_segs * sizeof(keel_hp_seg_desc_t)) < 0)
            return hp_drop_client_and_rollback(ctx);
        keel_hp_slab_t *slab = hp_find_slab(ctx, meta.slab_id);
        if (!slab || slab->committed || meta.slab_id != ctx->in_flight_slab_id ||
            meta.slot_index >= KEEL_HP_MAX_FN_SLOTS ||
            (ctx->direct_slot && meta.slot_index != ctx->direct_index) ||
            mprotect(slab->base, slab->total_bytes, PROT_READ | PROT_WRITE) != 0 ||
            keel_hp_recv_all(ctx->client_fd, slab->base, slab->total_bytes) < 0)
            return hp_drop_client_and_rollback(ctx);
        for (uint32_t i = 0; i < meta.num_segs; ++i) {
            int prot;
            char *seg_ptr;
            uint64_t seg_base;
            if (segs[i].page_offset > slab->total_bytes ||
                segs[i].page_bytes == 0 ||
                segs[i].page_bytes > slab->total_bytes - segs[i].page_offset)
                return hp_drop_client_and_rollback(ctx);
            /* Strict W^X: never combine PROT_WRITE and PROT_EXEC. */
            prot = (segs[i].prot_kind == KEEL_HP_PROT_RW) ? (PROT_READ | PROT_WRITE)
                 : (segs[i].prot_kind == KEEL_HP_PROT_RX) ? (PROT_READ | PROT_EXEC)
                 : PROT_READ;
            seg_ptr = (char *)slab->base + segs[i].page_offset;
            if (mprotect(seg_ptr, (size_t)segs[i].page_bytes, prot) != 0)
                return hp_drop_client_and_rollback(ctx);
            seg_base = (uint64_t)(uintptr_t)seg_ptr;
            if (segs[i].prot_kind == KEEL_HP_PROT_RX) {
                __builtin___clear_cache(seg_ptr, seg_ptr + segs[i].page_bytes);
                if (meta.entry_addr >= seg_base &&
                    meta.entry_addr < seg_base + segs[i].page_bytes)
                    entry_exec_ok = 1;
            }
        }
        if (!entry_exec_ok) return hp_drop_client_and_rollback(ctx);
        slab->eh_frame_addr = (uintptr_t)meta.eh_frame_addr;
        slab->eh_frame_size = (size_t)meta.eh_frame_size;
        hp_toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 1);
        atomic_store_explicit(&slab->scc_refcount, 1, memory_order_release);
        slab->committed = 1;
        ctx->in_flight_slab_id = 0;

        uint32_t old_sid = ctx->slot_slab_id[meta.slot_index];
        ctx->slot_slab_id[meta.slot_index] = slab->slab_id;
        atomic_store_explicit(&ctx->fn_slots[meta.slot_index],
                              (uintptr_t)meta.entry_addr, memory_order_release);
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
        if (keel_hp_send_all(ctx->client_fd, &ack, sizeof(ack)) < 0)
            return hp_drop_client_and_rollback(ctx);
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RETIRE_SLAB) {
        uint32_t sid = 0;
        uint32_t rc = 1;
        keel_hp_slab_t *slab;
        if (hdr.payload_len != sizeof(sid) ||
            keel_hp_recv_all(ctx->client_fd, &sid, sizeof(sid)) < 0)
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
    struct pollfd pfds[2] = {{ .fd = ctx->listen_fd, .events = POLLIN },
                             { .fd = ctx->client_fd, .events = POLLIN }};
    if (poll(pfds, 2, timeout_ms) <= 0) return 0;
    if (pfds[1].revents & (POLLIN | POLLHUP | POLLERR)) return hp_handle_client_msg(ctx);
    if (!(pfds[0].revents & POLLIN)) return 0;
    int cfd = accept(ctx->listen_fd, NULL, NULL);
    if (cfd < 0) return 0;
#if defined(__linux__)
    if (ctx->direct_slot) {
        struct ucred peer;
        socklen_t size = sizeof(peer);
        struct timeval timeout = { .tv_sec = 2 };
        if (getsockopt(cfd, SOL_SOCKET, SO_PEERCRED, &peer, &size) != 0 || peer.uid != geteuid() ||
            setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) != 0 ||
            setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) != 0) {
            close(cfd);
            return 0;
        }
    }
#endif
    hp_drop_client_and_rollback(ctx);
    ctx->client_fd = cfd;
    return 0;
}

#if defined(__linux__) && defined(__x86_64__)
_Static_assert(offsetof(keel_hp_direct_slot_t, readers) == 8, "Direct slot ABI");
_Static_assert(sizeof(keel_cleanup_node_t) == 32 && _Alignof(keel_cleanup_node_t) <= 16, "Direct cleanup ABI");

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
static int hp_direct_lock = -1;

/* Keep the lockfile itself permanently: unlinking it would split ownership. */
static int hp_direct_listen(keel_dev_ctx_t *ctx, const char *path) {
    char lock_path[sizeof(((struct sockaddr_un *)0)->sun_path) + sizeof(".lock")];
    struct stat st;
    if (!path || !*path) return EINVAL;
    if (strlen(path) >= sizeof(((struct sockaddr_un *)0)->sun_path)) return ENAMETOOLONG;
    snprintf(lock_path, sizeof(lock_path), "%s.lock", path);
    int fd = open(lock_path, O_CREAT | O_RDWR | O_CLOEXEC, 0600);
    if (fd < 0) return errno;
    if (flock(fd, LOCK_EX | LOCK_NB) < 0) { int error = errno; close(fd); return error; }
    int error = 0;
    if (lstat(path, &st) == 0) {
        if (!S_ISSOCK(st.st_mode)) error = EADDRINUSE;
        else if (unlink(path) < 0) error = errno;
    } else if (errno != ENOENT) error = errno;
    if (!error) error = hp_listen(ctx, path);
    if (error) close(fd);
    else hp_direct_lock = fd;
    return error;
}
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
    int error = atomic_load(&hp_direct_running) ? EALREADY : hp_direct_listen(ctx, path);
    if (error == 0) {
        strcpy(hp_direct_path, path);
        ctx->direct_slot = slot;
        ctx->direct_index = index;
        for (uint32_t i = 0; i < KEEL_HP_MAX_EXPORTS && exports[i].name[0]; ++i)
            ctx->exports[ctx->export_count++] = exports[i];
        atomic_store(&hp_direct_running, 1);
        error = pthread_create(&hp_direct_thread, NULL, hp_direct_poll, ctx);
        if (error == 0) return 0;
        atomic_store(&hp_direct_running, 0);
        keel_hp_shutdown(ctx, hp_direct_path);
        close(hp_direct_lock);
        hp_direct_lock = -1;
    }
    fprintf(stderr, "hotpatch: starting listener at '%s' failed: %s\n", path ? path : "", strerror(error));
    return EXIT_FAILURE;
}

void keel_hp_direct_stop(void) {
    if (!atomic_exchange(&hp_direct_running, 0)) return;
    pthread_join(hp_direct_thread, NULL);
    keel_hp_shutdown(&hp_direct_ctx, hp_direct_path);
    close(hp_direct_lock);
    hp_direct_lock = -1;
}
#endif

#endif /* _WIN32 */

int32_t keel_rt_hotpatch_object_uds(const char *object_path, const char *uds_socket_path,
                                    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
                                    uint64_t *out_entry_addr, uint64_t *out_epoch, char *err_buf, size_t err_cap) {
    return keel_hp_relocate_object_uds(
        object_path, uds_socket_path, entry_symbol, slot_index, addr_hint,
        out_entry_addr, out_epoch, err_buf, err_cap);
}
