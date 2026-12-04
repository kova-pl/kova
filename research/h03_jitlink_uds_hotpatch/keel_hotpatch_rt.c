#define _GNU_SOURCE
#include "keel_hotpatch_rt.h"

#include <errno.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

/* libgcc_s / libunwind dynamic DWARF .eh_frame hooks */
extern void __register_frame(const void *begin);
extern void __deregister_frame(const void *begin);

static int read_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    for (size_t got = 0; got < len;) {
        ssize_t n = recv(fd, p + got, len - got, 0);
        if (n == 0) return -1;
        if (n < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        got += (size_t)n;
    }
    return 0;
}

static int write_exact(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    for (size_t sent = 0; sent < len;) {
        ssize_t n = send(fd, p + sent, len - sent, MSG_NOSIGNAL);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static void toggle_eh_frame(uintptr_t addr, size_t size, int reg) {
    if (addr == 0 || size == 0) return;
#if defined(__APPLE__)
    const uint8_t *p = (const uint8_t *)addr, *end = p + size;
    while (p + 8 <= end) {
        uint32_t len = 0, cie_id = 0;
        memcpy(&len, p, 4);
        if (len == 0) break;
        memcpy(&cie_id, p + 4, 4);
        if (cie_id != 0) (reg ? __register_frame : __deregister_frame)(p);
        p += 4 + len;
    }
#else
    /* GNU libgcc_s expects the null-terminated .eh_frame section base once. */
    (reg ? __register_frame : __deregister_frame)((const void *)addr);
#endif
}

static keel_hp_slab_t *find_slab(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    if (slab_id == 0) return NULL;
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (ctx->slabs[i].active && ctx->slabs[i].slab_id == slab_id) return &ctx->slabs[i];
    }
    return NULL;
}

static void destroy_slab(keel_dev_ctx_t *ctx, keel_hp_slab_t *slab) {
    if (!slab || !slab->active) return;
    if (slab->committed && slab->eh_frame_addr != 0) {
        toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 0);
    }
    if (slab->base && slab->total_bytes > 0) munmap(slab->base, slab->total_bytes);
    memset(slab, 0, sizeof(*slab));
    ctx->reclaimed_slabs_count++;
}

static void drop_client_and_rollback(keel_dev_ctx_t *ctx) {
    if (ctx->in_flight_slab_id != 0) {
        keel_hp_slab_t *s = find_slab(ctx, ctx->in_flight_slab_id);
        if (s && !s->committed) {
            if (s->base && s->total_bytes > 0) munmap(s->base, s->total_bytes);
            memset(s, 0, sizeof(*s));
        }
        ctx->in_flight_slab_id = 0;
    }
    if (ctx->client_fd >= 0) {
        close(ctx->client_fd);
        ctx->client_fd = -1;
    }
}

int keel_hp_init(keel_dev_ctx_t *ctx, const char *uds_path) {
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
    return 0;
}

void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path) {
    drop_client_and_rollback(ctx);
    if (ctx->listen_fd >= 0) close(ctx->listen_fd);
    ctx->listen_fd = -1;
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (ctx->slabs[i].active) destroy_slab(ctx, &ctx->slabs[i]);
    }
    if (uds_path) unlink(uds_path);
}

int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr) {
    if (ctx->export_count >= KEEL_HP_MAX_EXPORTS) return -1;
    keel_hp_export_sym_t *s = &ctx->exports[ctx->export_count++];
    memset(s, 0, sizeof(*s));
    strncpy(s->name, name, sizeof(s->name) - 1);
    s->addr = (uint64_t)addr;
    return 0;
}

uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    if (slot_idx >= KEEL_HP_MAX_FN_SLOTS) return 0;
    keel_hp_slab_t *slab = find_slab(ctx, ctx->slot_slab_id[slot_idx]);
    if (!slab || !slab->committed) return 0;
    atomic_fetch_add_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    return slab->slab_id;
}

int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    keel_hp_slab_t *slab = find_slab(ctx, slab_id);
    if (!slab) return -1;
    int32_t prev = atomic_fetch_sub_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    if (prev <= 1 && slab->retired_pending) {
        destroy_slab(ctx, slab);
        return 1;
    }
    return 0;
}

static int handle_client_msg(keel_dev_ctx_t *ctx) {
    keel_hp_msg_hdr_t hdr;
    if (read_exact(ctx->client_fd, &hdr, sizeof(hdr)) < 0 || hdr.magic != KEEL_HP_MAGIC) {
        drop_client_and_rollback(ctx);
        return -1;
    }
    if (hdr.opcode == KEEL_HP_OP_QUERY_SYMBOLS) {
        uint32_t count = ctx->export_count;
        if (write_exact(ctx->client_fd, &count, sizeof(count)) < 0 ||
            (count > 0 && write_exact(ctx->client_fd, ctx->exports, count * sizeof(keel_hp_export_sym_t)) < 0)) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RESERVE_SLAB) {
        struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } req;
        if (hdr.payload_len != sizeof(req) || read_exact(ctx->client_fd, &req, sizeof(req)) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        size_t pg = (size_t)(req.page_size ? req.page_size : 4096);
        size_t total = ((size_t)req.total_bytes + pg - 1) & ~(pg - 1);
        keel_hp_slab_t *slot = NULL;
        for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
            if (!ctx->slabs[i].active) { slot = &ctx->slabs[i]; break; }
        }
        void *mem = slot ? mmap((void *)(uintptr_t)req.addr_hint, total, PROT_NONE,
                                MAP_PRIVATE | MAP_ANONYMOUS, -1, 0) : MAP_FAILED;
        struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } resp = {1, 0, 0};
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
        if (write_exact(ctx->client_fd, &resp, sizeof(resp)) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_COMMIT_SLAB) {
        struct {
            uint32_t slab_id, slot_index;
            uint64_t entry_addr, eh_frame_addr, eh_frame_size;
            uint32_t num_segs, pad;
        } meta;
        keel_hp_seg_desc_t segs[KEEL_HP_MAX_SEGS];
        if (read_exact(ctx->client_fd, &meta, sizeof(meta)) < 0 || meta.num_segs > KEEL_HP_MAX_SEGS ||
            read_exact(ctx->client_fd, segs, meta.num_segs * sizeof(keel_hp_seg_desc_t)) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        keel_hp_slab_t *slab = find_slab(ctx, meta.slab_id);
        if (!slab || meta.slot_index >= KEEL_HP_MAX_FN_SLOTS ||
            mprotect(slab->base, slab->total_bytes, PROT_READ | PROT_WRITE) != 0 ||
            read_exact(ctx->client_fd, slab->base, slab->total_bytes) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        for (uint32_t i = 0; i < meta.num_segs; ++i) {
            int prot = (segs[i].prot_kind == KEEL_HP_PROT_RW) ? (PROT_READ | PROT_WRITE)
                     : (segs[i].prot_kind == KEEL_HP_PROT_RX) ? (PROT_READ | PROT_EXEC) : PROT_READ;
            char *seg_ptr = (char *)slab->base + segs[i].page_offset;
            if (mprotect(seg_ptr, (size_t)segs[i].page_bytes, prot) != 0) {
                drop_client_and_rollback(ctx);
                return -1;
            }
            if (segs[i].prot_kind == KEEL_HP_PROT_RX) {
                __builtin___clear_cache(seg_ptr, seg_ptr + segs[i].page_bytes);
            }
        }
        slab->eh_frame_addr = (uintptr_t)meta.eh_frame_addr;
        slab->eh_frame_size = (size_t)meta.eh_frame_size;
        toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 1);
        atomic_store_explicit(&slab->scc_refcount, 1, memory_order_release);
        slab->committed = 1;
        ctx->in_flight_slab_id = 0;

        uint32_t old_sid = ctx->slot_slab_id[meta.slot_index];
        ctx->slot_slab_id[meta.slot_index] = slab->slab_id;
        atomic_store_explicit(&ctx->fn_slots[meta.slot_index], (uintptr_t)meta.entry_addr, memory_order_release);
        uint64_t new_ep = atomic_fetch_add_explicit(&ctx->epoch, 1, memory_order_acq_rel) + 1;
        if (old_sid != 0 && old_sid != slab->slab_id) {
            keel_hp_slab_t *old_slab = find_slab(ctx, old_sid);
            if (old_slab) {
                old_slab->retired_pending = 1;
                keel_hp_release_slab_scc(ctx, old_sid);
            }
        }
        struct { uint32_t status, pad; uint64_t active_epoch; } ack = {0, 0, new_ep};
        if (write_exact(ctx->client_fd, &ack, sizeof(ack)) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RETIRE_SLAB) {
        uint32_t sid = 0, rc = 1;
        if (hdr.payload_len != sizeof(sid) || read_exact(ctx->client_fd, &sid, sizeof(sid)) < 0) {
            drop_client_and_rollback(ctx);
            return -1;
        }
        keel_hp_slab_t *slab = find_slab(ctx, sid);
        if (slab && atomic_load_explicit(&slab->scc_refcount, memory_order_acquire) <= 0) {
            destroy_slab(ctx, slab);
            rc = 0;
        }
        write_exact(ctx->client_fd, &rc, sizeof(rc));
        return 1;
    }
    drop_client_and_rollback(ctx);
    return -1;
}

int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms) {
    struct pollfd pfds[2];
    nfds_t nfds = 0;
    pfds[nfds++] = (struct pollfd){ctx->listen_fd, POLLIN, 0};
    if (ctx->client_fd >= 0) pfds[nfds++] = (struct pollfd){ctx->client_fd, POLLIN, 0};
    if (poll(pfds, nfds, timeout_ms) <= 0) return 0;
    if (pfds[0].revents & POLLIN) {
        int cfd = accept(ctx->listen_fd, NULL, NULL);
        if (cfd >= 0) {
            drop_client_and_rollback(ctx);
            ctx->client_fd = cfd;
        }
    }
    if (nfds == 2 && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR))) {
        return handle_client_msg(ctx);
    }
    return 0;
}
