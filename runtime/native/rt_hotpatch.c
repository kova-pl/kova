#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "keel/runtime/rt_hotpatch.h"
#include "../../../compiler/backend/llvm/bridge/hotpatch_reloc_core.h"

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

#include <errno.h>
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#if defined(__GNUC__) || defined(__clang__)
__attribute__((weak)) extern void __register_frame(const void *begin);
__attribute__((weak)) extern void __deregister_frame(const void *begin);
#endif

static int hp_read_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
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

static int hp_write_exact(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    int flags = 0;
#ifdef MSG_NOSIGNAL
    flags = MSG_NOSIGNAL;
#endif
    while (sent < len) {
        ssize_t n = send(fd, p + sent, len - sent, flags);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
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
    size_t i;
    if (!ctx || slab_id == 0) return NULL;
    for (i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (ctx->slabs[i].active && ctx->slabs[i].slab_id == slab_id) {
            return &ctx->slabs[i];
        }
    }
    return NULL;
}

static void hp_destroy_slab(keel_dev_ctx_t *ctx, keel_hp_slab_t *slab) {
    if (!slab || !slab->active) return;
    if (slab->committed && slab->eh_frame_addr != 0) {
        hp_toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 0);
    }
    if (slab->base && slab->total_bytes > 0) {
        munmap(slab->base, slab->total_bytes);
    }
    memset(slab, 0, sizeof(*slab));
    ctx->reclaimed_slabs_count++;
}

static void hp_drop_client_and_rollback(keel_dev_ctx_t *ctx) {
    if (ctx->in_flight_slab_id != 0) {
        keel_hp_slab_t *s = hp_find_slab(ctx, ctx->in_flight_slab_id);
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
    struct sockaddr_un addr;
    int fd;
    if (!ctx || !uds_path || !uds_path[0]) return -1;
    memset(ctx, 0, sizeof(*ctx));
    ctx->listen_fd = -1;
    ctx->client_fd = -1;
    ctx->next_slab_id = 1;
    if (strlen(uds_path) >= sizeof(addr.sun_path)) return -1;
    unlink(uds_path);

    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, uds_path, strlen(uds_path));
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 || listen(fd, 4) < 0) {
        close(fd);
        return -1;
    }
    ctx->listen_fd = fd;
    return 0;
}

void keel_hp_shutdown(keel_dev_ctx_t *ctx, const char *uds_path) {
    size_t i;
    if (!ctx) return;
    hp_drop_client_and_rollback(ctx);
    if (ctx->listen_fd >= 0) close(ctx->listen_fd);
    ctx->listen_fd = -1;
    for (i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (ctx->slabs[i].active) hp_destroy_slab(ctx, &ctx->slabs[i]);
    }
    if (uds_path && uds_path[0]) unlink(uds_path);
}

int keel_hp_register_export(keel_dev_ctx_t *ctx, const char *name, uintptr_t addr) {
    keel_hp_export_sym_t *s;
    size_t len;
    if (!ctx || !name || !name[0] || addr == 0) return -1;
    if (ctx->export_count >= KEEL_HP_MAX_EXPORTS) return -1;
    len = strlen(name);
    if (len >= sizeof(s->name)) return -1;
    s = &ctx->exports[ctx->export_count++];
    memset(s, 0, sizeof(*s));
    memcpy(s->name, name, len);
    s->addr = (uint64_t)addr;
    return 0;
}

uint32_t keel_hp_pin_slot_scc(keel_dev_ctx_t *ctx, uint32_t slot_idx) {
    keel_hp_slab_t *slab;
    if (!ctx || slot_idx >= KEEL_HP_MAX_FN_SLOTS) return 0;
    slab = hp_find_slab(ctx, ctx->slot_slab_id[slot_idx]);
    if (!slab || !slab->committed) return 0;
    atomic_fetch_add_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    return slab->slab_id;
}

int keel_hp_release_slab_scc(keel_dev_ctx_t *ctx, uint32_t slab_id) {
    keel_hp_slab_t *slab = hp_find_slab(ctx, slab_id);
    int32_t prev;
    if (!slab) return -1;
    prev = atomic_fetch_sub_explicit(&slab->scc_refcount, 1, memory_order_acq_rel);
    if (prev <= 1 && slab->retired_pending) {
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
    if (hp_read_exact(ctx->client_fd, &hdr, sizeof(hdr)) < 0 || hdr.magic != KEEL_HP_MAGIC) {
        hp_drop_client_and_rollback(ctx);
        return -1;
    }
    if (hdr.opcode == KEEL_HP_OP_QUERY_SYMBOLS) {
        uint32_t count = ctx->export_count;
        if (hdr.payload_len != 0 ||
            hp_write_exact(ctx->client_fd, &count, sizeof(count)) < 0 ||
            (count > 0 && hp_write_exact(ctx->client_fd, ctx->exports,
                                         count * sizeof(keel_hp_export_sym_t)) < 0)) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RESERVE_SLAB) {
        struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } req;
        struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } resp;
        size_t pg;
        size_t total;
        keel_hp_slab_t *slot = NULL;
        void *mem;
        size_t i;
        if (hdr.payload_len != sizeof(req) ||
            hp_read_exact(ctx->client_fd, &req, sizeof(req)) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        pg = (size_t)(req.page_size ? req.page_size : 4096u);
        if ((pg & (pg - 1u)) != 0 || req.total_bytes == 0 || req.total_bytes > 67108864u) {
            resp.status = 1;
            resp.slab_id = 0;
            resp.remote_base = 0;
            (void)hp_write_exact(ctx->client_fd, &resp, sizeof(resp));
            return 1;
        }
        total = ((size_t)req.total_bytes + pg - 1u) & ~(pg - 1u);
        if (ctx->in_flight_slab_id != 0) {
            keel_hp_slab_t *prev = hp_find_slab(ctx, ctx->in_flight_slab_id);
            if (prev && !prev->committed) {
                if (prev->base && prev->total_bytes > 0) munmap(prev->base, prev->total_bytes);
                memset(prev, 0, sizeof(*prev));
            }
            ctx->in_flight_slab_id = 0;
        }
        for (i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
            if (!ctx->slabs[i].active) { slot = &ctx->slabs[i]; break; }
        }
        mem = slot ? mmap((void *)(uintptr_t)req.addr_hint, total, PROT_NONE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0) : MAP_FAILED;
        resp.status = 1;
        resp.slab_id = 0;
        resp.remote_base = 0;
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
        if (hp_write_exact(ctx->client_fd, &resp, sizeof(resp)) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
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
        keel_hp_slab_t *slab;
        uint32_t i;
        int entry_exec_ok = 0;
        uint32_t old_sid;
        uint64_t new_ep;
        struct { uint32_t status; uint32_t pad; uint64_t active_epoch; } ack;

        if (hp_read_exact(ctx->client_fd, &meta, sizeof(meta)) < 0 ||
            meta.num_segs == 0 || meta.num_segs > KEEL_HP_MAX_SEGS ||
            hp_read_exact(ctx->client_fd, segs, meta.num_segs * sizeof(keel_hp_seg_desc_t)) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        slab = hp_find_slab(ctx, meta.slab_id);
        if (!slab || slab->committed || meta.slab_id != ctx->in_flight_slab_id ||
            meta.slot_index >= KEEL_HP_MAX_FN_SLOTS ||
            mprotect(slab->base, slab->total_bytes, PROT_READ | PROT_WRITE) != 0 ||
            hp_read_exact(ctx->client_fd, slab->base, slab->total_bytes) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        for (i = 0; i < meta.num_segs; ++i) {
            int prot;
            char *seg_ptr;
            uint64_t seg_base;
            if (segs[i].page_offset > slab->total_bytes ||
                segs[i].page_bytes == 0 ||
                segs[i].page_bytes > slab->total_bytes - segs[i].page_offset) {
                hp_drop_client_and_rollback(ctx);
                return -1;
            }
            /* Strict W^X: never combine PROT_WRITE and PROT_EXEC. */
            prot = (segs[i].prot_kind == KEEL_HP_PROT_RW) ? (PROT_READ | PROT_WRITE)
                 : (segs[i].prot_kind == KEEL_HP_PROT_RX) ? (PROT_READ | PROT_EXEC)
                 : PROT_READ;
            seg_ptr = (char *)slab->base + segs[i].page_offset;
            if (mprotect(seg_ptr, (size_t)segs[i].page_bytes, prot) != 0) {
                hp_drop_client_and_rollback(ctx);
                return -1;
            }
            seg_base = (uint64_t)(uintptr_t)seg_ptr;
            if (segs[i].prot_kind == KEEL_HP_PROT_RX) {
                __builtin___clear_cache(seg_ptr, seg_ptr + segs[i].page_bytes);
                if (meta.entry_addr >= seg_base &&
                    meta.entry_addr < seg_base + segs[i].page_bytes) {
                    entry_exec_ok = 1;
                }
            }
        }
        if (!entry_exec_ok) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        slab->eh_frame_addr = (uintptr_t)meta.eh_frame_addr;
        slab->eh_frame_size = (size_t)meta.eh_frame_size;
        hp_toggle_eh_frame(slab->eh_frame_addr, slab->eh_frame_size, 1);
        atomic_store_explicit(&slab->scc_refcount, 1, memory_order_release);
        slab->committed = 1;
        ctx->in_flight_slab_id = 0;

        old_sid = ctx->slot_slab_id[meta.slot_index];
        ctx->slot_slab_id[meta.slot_index] = slab->slab_id;
        atomic_store_explicit(&ctx->fn_slots[meta.slot_index],
                              (uintptr_t)meta.entry_addr, memory_order_release);
        new_ep = atomic_fetch_add_explicit(&ctx->epoch, 1, memory_order_acq_rel) + 1;
        if (old_sid != 0 && old_sid != slab->slab_id) {
            keel_hp_slab_t *old_slab = hp_find_slab(ctx, old_sid);
            if (old_slab) {
                old_slab->retired_pending = 1;
                (void)keel_hp_release_slab_scc(ctx, old_sid);
            }
        }
        ack.status = 0;
        ack.pad = 0;
        ack.active_epoch = new_ep;
        if (hp_write_exact(ctx->client_fd, &ack, sizeof(ack)) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        return 1;
    }
    if (hdr.opcode == KEEL_HP_OP_RETIRE_SLAB) {
        uint32_t sid = 0;
        uint32_t rc = 1;
        keel_hp_slab_t *slab;
        if (hdr.payload_len != sizeof(sid) ||
            hp_read_exact(ctx->client_fd, &sid, sizeof(sid)) < 0) {
            hp_drop_client_and_rollback(ctx);
            return -1;
        }
        slab = hp_find_slab(ctx, sid);
        if (slab && atomic_load_explicit(&slab->scc_refcount, memory_order_acquire) <= 0) {
            hp_destroy_slab(ctx, slab);
            rc = 0;
        }
        (void)hp_write_exact(ctx->client_fd, &rc, sizeof(rc));
        return 1;
    }
    hp_drop_client_and_rollback(ctx);
    return -1;
}

int keel_hp_poll_once(keel_dev_ctx_t *ctx, int timeout_ms) {
    struct pollfd pfds[2];
    nfds_t nfds = 0;
    if (!ctx || ctx->listen_fd < 0) return -1;
    pfds[nfds].fd = ctx->listen_fd;
    pfds[nfds].events = POLLIN;
    pfds[nfds].revents = 0;
    nfds++;
    if (ctx->client_fd >= 0) {
        pfds[nfds].fd = ctx->client_fd;
        pfds[nfds].events = POLLIN;
        pfds[nfds].revents = 0;
        nfds++;
    }
    if (poll(pfds, nfds, timeout_ms) <= 0) return 0;
    if (pfds[0].revents & POLLIN) {
        int cfd = accept(ctx->listen_fd, NULL, NULL);
        if (cfd >= 0) {
            hp_drop_client_and_rollback(ctx);
            ctx->client_fd = cfd;
        }
    }
    if (nfds == 2 && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR))) {
        return hp_handle_client_msg(ctx);
    }
    return 0;
}

#endif /* _WIN32 */

int32_t keel_rt_hotpatch_object_uds(
    const char *object_path,
    const char *uds_socket_path,
    const char *entry_symbol,
    uint32_t slot_index,
    uint64_t addr_hint,
    uint64_t *out_entry_addr,
    uint64_t *out_epoch,
    char *err_buf,
    size_t err_cap)
{
    return keel_hp_relocate_object_uds(
        object_path, uds_socket_path, entry_symbol, slot_index, addr_hint,
        out_entry_addr, out_epoch, err_buf, err_cap);
}
