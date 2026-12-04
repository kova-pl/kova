#define _GNU_SOURCE
#include "keel_hotpatch_rt_v2.h"

#include <errno.h>
#include <poll.h>
#include <sched.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

extern void __register_frame(const void *begin);
extern void __deregister_frame(const void *begin);

static int rx_all(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    for (size_t g = 0; g < len;) {
        ssize_t n = recv(fd, p + g, len - g, 0);
        if (n == 0) return -1;
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        g += (size_t)n;
    }
    return 0;
}

static int tx_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    for (size_t s = 0; s < len;) {
        ssize_t n = send(fd, p + s, len - s, MSG_NOSIGNAL);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return -1;
        }
        s += (size_t)n;
    }
    return 0;
}

static void destroy_snap(keel_hp2_ctx_t *ctx, keel_epoch_snap_t *snap) {
    if (!snap || !snap->active) return;
    for (uint32_t i = 0; i < snap->eh_count; ++i) {
        if (snap->ehs[i].eh_addr != 0 && snap->ehs[i].eh_size != 0) {
            __deregister_frame((const void *)(uintptr_t)snap->ehs[i].eh_addr);
        }
    }
    if (snap->slab_base && snap->slab_bytes > 0) {
        munmap(snap->slab_base, snap->slab_bytes);
    }
    if (snap->state_ptr) {
        free(snap->state_ptr);
    }
    memset(snap, 0, sizeof(*snap));
    ctx->reclaimed_count++;
}

static void drop_client(keel_hp2_ctx_t *ctx) {
    if (ctx->rsv_base && ctx->rsv_bytes > 0) {
        munmap(ctx->rsv_base, ctx->rsv_bytes);
    }
    ctx->rsv_base = NULL;
    ctx->rsv_bytes = 0;
    ctx->rsv_slab_id = 0;
    if (ctx->client_fd >= 0) {
        close(ctx->client_fd);
        ctx->client_fd = -1;
    }
}

int keel_hp2_init(keel_hp2_ctx_t *ctx, const char *uds_path, void *init_state, size_t init_state_bytes) {
    memset(ctx, 0, sizeof(*ctx));
    ctx->listen_fd = -1;
    ctx->client_fd = -1;
    ctx->next_slab_id = 1;
    unlink(uds_path);

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, uds_path, sizeof(addr.sun_path) - 1);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(fd, 4) < 0) {
        close(fd);
        return -1;
    }
    ctx->listen_fd = fd;

    keel_epoch_snap_t *boot = &ctx->ring[0];
    boot->active = 1;
    boot->epoch = 0;
    boot->state_bytes = init_state_bytes;
    boot->state_ptr = calloc(1, init_state_bytes);
    if (init_state && init_state_bytes > 0) {
        memcpy(boot->state_ptr, init_state, init_state_bytes);
    }
    atomic_store_explicit(&boot->pin_rc, 1, memory_order_release);
    atomic_store_explicit(&ctx->active_snap, boot, memory_order_release);
    return 0;
}

void keel_hp2_shutdown(keel_hp2_ctx_t *ctx, const char *uds_path) {
    drop_client(ctx);
    if (ctx->listen_fd >= 0) close(ctx->listen_fd);
    ctx->listen_fd = -1;
    for (size_t i = 0; i < KEEL_HP2_RING_CAP; ++i) {
        if (ctx->ring[i].active) destroy_snap(ctx, &ctx->ring[i]);
    }
    if (uds_path) unlink(uds_path);
}

int keel_hp2_register_export(keel_hp2_ctx_t *ctx, const char *name, uintptr_t addr) {
    if (ctx->export_count >= KEEL_HP2_MAX_EXPORTS) return -1;
    keel_hp2_export_t *e = &ctx->exports[ctx->export_count++];
    memset(e, 0, sizeof(*e));
    strncpy(e->name, name, sizeof(e->name) - 1);
    e->addr = (uint64_t)addr;
    return 0;
}

keel_epoch_snap_t *keel_hp2_acquire_epoch(keel_hp2_ctx_t *ctx) {
    for (;;) {
        keel_epoch_snap_t *s = atomic_load_explicit(&ctx->active_snap, memory_order_acquire);
        int32_t old_rc = atomic_load_explicit(&s->pin_rc, memory_order_relaxed);
        if (old_rc <= 0) continue;
        if (atomic_compare_exchange_weak_explicit(
                &s->pin_rc, &old_rc, old_rc + 1, memory_order_acq_rel, memory_order_relaxed)) {
            return s;
        }
    }
}

void keel_hp2_release_epoch(keel_hp2_ctx_t *ctx, keel_epoch_snap_t *snap) {
    if (!snap) return;
    int32_t prev = atomic_fetch_sub_explicit(&snap->pin_rc, 1, memory_order_acq_rel);
    if (prev == 1 && snap->retired_pending) {
        destroy_snap(ctx, snap);
    }
}

static int handle_msg(keel_hp2_ctx_t *ctx) {
    keel_hp2_msg_hdr_t hdr;
    if (rx_all(ctx->client_fd, &hdr, sizeof(hdr)) < 0 || hdr.magic != KEEL_HP2_MAGIC) {
        drop_client(ctx);
        return -1;
    }
    if (hdr.opcode == KEEL_HP2_OP_QUERY_SYMBOLS) {
        uint32_t c = ctx->export_count;
        if (tx_all(ctx->client_fd, &c, sizeof(c)) < 0 ||
            (c > 0 && tx_all(ctx->client_fd, ctx->exports, c * sizeof(keel_hp2_export_t)) < 0)) {
            drop_client(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP2_OP_RESERVE_SLAB) {
        struct { uint64_t total_bytes, page_size, addr_hint; } req;
        if (rx_all(ctx->client_fd, &req, sizeof(req)) < 0) { drop_client(ctx); return -1; }
        size_t pg = (size_t)(req.page_size ? req.page_size : 4096);
        size_t total = ((size_t)req.total_bytes + pg - 1) & ~(pg - 1);
        void *mem = mmap((void *)(uintptr_t)req.addr_hint, total, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        struct { uint32_t status, slab_id; uint64_t remote_base; } resp = {1, 0, 0};
        if (mem != MAP_FAILED) {
            ctx->rsv_slab_id = ctx->next_slab_id++;
            ctx->rsv_base = mem;
            ctx->rsv_bytes = total;
            resp.status = 0;
            resp.slab_id = ctx->rsv_slab_id;
            resp.remote_base = (uint64_t)(uintptr_t)mem;
        }
        if (tx_all(ctx->client_fd, &resp, sizeof(resp)) < 0) { drop_client(ctx); return -1; }
        return 1;
    }
    if (hdr.opcode == KEEL_HP2_OP_COMMIT_BATCH || hdr.opcode == KEEL_HP2_OP_NONATOMIC_CONTROL) {
        struct {
            uint32_t slab_id, num_segs, num_binds, num_ehs;
            uint64_t projector_addr, new_state_bytes;
        } meta;
        keel_hp2_seg_desc_t segs[KEEL_HP2_MAX_SEGS];
        keel_hp2_slot_bind_t binds[KEEL_HP2_MAX_SLOTS];
        keel_hp2_eh_desc_t ehs[8];
        if (rx_all(ctx->client_fd, &meta, sizeof(meta)) < 0 ||
            meta.slab_id != ctx->rsv_slab_id || meta.num_segs > KEEL_HP2_MAX_SEGS ||
            meta.num_binds > KEEL_HP2_MAX_SLOTS || meta.num_ehs > 8 ||
            rx_all(ctx->client_fd, segs, meta.num_segs * sizeof(keel_hp2_seg_desc_t)) < 0 ||
            rx_all(ctx->client_fd, binds, meta.num_binds * sizeof(keel_hp2_slot_bind_t)) < 0 ||
            (meta.num_ehs > 0 && rx_all(ctx->client_fd, ehs, meta.num_ehs * sizeof(keel_hp2_eh_desc_t)) < 0) ||
            mprotect(ctx->rsv_base, ctx->rsv_bytes, PROT_READ | PROT_WRITE) != 0 ||
            rx_all(ctx->client_fd, ctx->rsv_base, ctx->rsv_bytes) < 0) {
            drop_client(ctx);
            return -1;
        }
        for (uint32_t i = 0; i < meta.num_segs; ++i) {
            int prot = (segs[i].prot_kind == KEEL_HP2_PROT_RW) ? (PROT_READ | PROT_WRITE)
                     : (segs[i].prot_kind == KEEL_HP2_PROT_RX) ? (PROT_READ | PROT_EXEC) : PROT_READ;
            char *p = (char *)ctx->rsv_base + segs[i].page_offset;
            if (mprotect(p, (size_t)segs[i].page_bytes, prot) != 0) { drop_client(ctx); return -1; }
            if (segs[i].prot_kind == KEEL_HP2_PROT_RX) __builtin___clear_cache(p, p + segs[i].page_bytes);
        }
        for (uint32_t i = 0; i < meta.num_ehs; ++i) {
            if (ehs[i].eh_addr && ehs[i].eh_size) __register_frame((const void *)(uintptr_t)ehs[i].eh_addr);
        }

        keel_epoch_snap_t *cur = atomic_load_explicit(&ctx->active_snap, memory_order_acquire);
        if (hdr.opcode == KEEL_HP2_OP_NONATOMIC_CONTROL) {
            /* Negative control: mutate cur->fn_slots in place with a brief yield between slots! */
            for (uint32_t i = 0; i < meta.num_binds; ++i) {
                cur->fn_slots[binds[i].slot_index] = (uintptr_t)binds[i].entry_addr;
                struct timespec ts = {0, 150000}; /* 150us window between slot 0 and slot 1 */
                nanosleep(&ts, NULL);
            }
            ctx->rsv_base = NULL; ctx->rsv_bytes = 0; ctx->rsv_slab_id = 0;
            struct { uint32_t status, pad; uint64_t epoch; } ack = {0, 0, cur->epoch};
            tx_all(ctx->client_fd, &ack, sizeof(ack));
            return 1;
        }

        keel_epoch_snap_t *next = NULL;
        for (size_t i = 0; i < KEEL_HP2_RING_CAP; ++i) {
            if (!ctx->ring[i].active) { next = &ctx->ring[i]; break; }
        }
        if (!next) { drop_client(ctx); return -1; }
        memset(next, 0, sizeof(*next));
        next->active = 1;
        next->epoch = cur->epoch + 1;
        next->slab_id = ctx->rsv_slab_id;
        next->slab_base = ctx->rsv_base;
        next->slab_bytes = ctx->rsv_bytes;
        next->eh_count = meta.num_ehs;
        if (meta.num_ehs > 0) memcpy(next->ehs, ehs, meta.num_ehs * sizeof(keel_hp2_eh_desc_t));
        memcpy(next->fn_slots, cur->fn_slots, sizeof(next->fn_slots));
        for (uint32_t i = 0; i < meta.num_binds; ++i) {
            next->fn_slots[binds[i].slot_index] = (uintptr_t)binds[i].entry_addr;
        }

        size_t st_sz = meta.new_state_bytes ? (size_t)meta.new_state_bytes : cur->state_bytes;
        next->state_bytes = st_sz;
        next->state_ptr = calloc(1, st_sz);
        if (meta.projector_addr != 0) {
            keel_state_projector_fn_t proj = (keel_state_projector_fn_t)(uintptr_t)meta.projector_addr;
            proj(cur->state_ptr, next->state_ptr);
        } else {
            memcpy(next->state_ptr, cur->state_ptr, cur->state_bytes < st_sz ? cur->state_bytes : st_sz);
        }

        ctx->rsv_base = NULL; ctx->rsv_bytes = 0; ctx->rsv_slab_id = 0;
        atomic_store_explicit(&next->pin_rc, 1, memory_order_release);

        /* Single atomic pointer publish: all N slots + projected StateRoot become visible together! */
        atomic_store_explicit(&ctx->active_snap, next, memory_order_release);
        cur->retired_pending = 1;
        keel_hp2_release_epoch(ctx, cur);

        struct { uint32_t status, pad; uint64_t epoch; } ack = {0, 0, next->epoch};
        tx_all(ctx->client_fd, &ack, sizeof(ack));
        return 1;
    }
    drop_client(ctx);
    return -1;
}

int keel_hp2_poll_once(keel_hp2_ctx_t *ctx, int timeout_ms) {
    struct pollfd pfds[2];
    nfds_t n = 0;
    pfds[n++] = (struct pollfd){ctx->listen_fd, POLLIN, 0};
    if (ctx->client_fd >= 0) pfds[n++] = (struct pollfd){ctx->client_fd, POLLIN, 0};
    if (poll(pfds, n, timeout_ms) <= 0) return 0;
    if (pfds[0].revents & POLLIN) {
        int cfd = accept(ctx->listen_fd, NULL, NULL);
        if (cfd >= 0) { drop_client(ctx); ctx->client_fd = cfd; }
    }
    if (n == 2 && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR))) return handle_msg(ctx);
    return 0;
}
