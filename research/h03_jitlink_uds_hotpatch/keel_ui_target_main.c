#define _GNU_SOURCE
#include "keel_hotpatch_rt.h"

#include <dlfcn.h>
#include <inttypes.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <unwind.h>

/*
 * Target keel-ui process harness linked with keel_hotpatch_rt.c (pure C11, zero LLVM).
 * Multiplexes STDIN UI control commands and AF_UNIX UDS hot-patch transactions via poll()
 * so out-of-process LLVMJITLink patches complete autonomously in microseconds.
 * Also supports a baseline DLOPEN command solely for Candidate A apples-to-apples timing.
 */

typedef struct unwind_walk_state {
    int64_t depth;
    uint64_t first_caller_pc;
} unwind_walk_state_t;

static _Unwind_Reason_Code unwind_step_cb(struct _Unwind_Context *ctx, void *arg) {
    unwind_walk_state_t *st = (unwind_walk_state_t *)arg;
    uintptr_t ip = _Unwind_GetIP(ctx);
    if (st->depth == 1 && ip != 0) {
        st->first_caller_pc = (uint64_t)ip;
    }
    if (ip != 0) {
        st->depth++;
    }
    return _URC_NO_REASON;
}

__attribute__((visibility("default")))
int64_t keel_rt_scale_bias(int64_t val, int64_t factor) {
    return val * factor + 7;
}

__attribute__((visibility("default")))
int64_t keel_rt_capture_unwind_depth(uint64_t *out_caller_pc) {
    unwind_walk_state_t st = {0, 0};
    _Unwind_Backtrace(unwind_step_cb, &st);
    if (out_caller_pc) {
        *out_caller_pc = st.first_caller_pc;
    }
    return st.depth;
}

static int64_t boot_render_step(keel_ui_state_root_t *state, int64_t delta) {
    state->counter += delta;
    state->badge_accum += 1;
    return state->counter;
}

static void audit_proc_maps(int *llvm_maps, int *orc_maps, int *rwx_maps, int *anon_rx_maps) {
    *llvm_maps = 0;
    *orc_maps = 0;
    *rwx_maps = 0;
    *anon_rx_maps = 0;
    FILE *fp = fopen("/proc/self/maps", "r");
    if (!fp) return;
    char line[1024];
    while (fgets(line, sizeof(line), fp)) {
        char perms[8] = {0};
        unsigned long start = 0, end = 0, offset = 0, inode = 0;
        char dev[16] = {0};
        char path[512] = {0};
        int n = sscanf(line, "%lx-%lx %7s %lx %15s %lu %511[^\n]",
                       &start, &end, perms, &offset, dev, &inode, path);
        if (n >= 3) {
            if (strstr(perms, "rwx") != NULL) (*rwx_maps)++;
            if (strcmp(perms, "r-xp") == 0 && (n < 7 || path[0] == '\0')) (*anon_rx_maps)++;
        }
        if (n >= 7) {
            if (strstr(path, "libLLVM") != NULL || strstr(path, "LLVM") != NULL) (*llvm_maps)++;
            if (strstr(path, "orc_rt") != NULL || strstr(path, "orc-rt") != NULL) (*orc_maps)++;
        }
    }
    fclose(fp);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s <uds_socket_path>\n", argv[0]);
        return 2;
    }
    const char *uds_path = argv[1];
    keel_dev_ctx_t ctx;
    if (keel_hp_init(&ctx, uds_path) != 0) {
        fprintf(stderr, "keel_hp_init failed\n");
        return 1;
    }

    keel_hp_register_export(&ctx, "keel_rt_scale_bias", (uintptr_t)&keel_rt_scale_bias);
    keel_hp_register_export(&ctx, "keel_rt_capture_unwind_depth", (uintptr_t)&keel_rt_capture_unwind_depth);
    atomic_store_explicit(&ctx.fn_slots[0], (uintptr_t)&boot_render_step, memory_order_release);

    keel_ui_state_root_t ui_state;
    memset(&ui_state, 0, sizeof(ui_state));
    void *last_dl_handle = NULL;

    printf("READY pid=%d boot_fn=0x%" PRIxPTR "\n", (int)getpid(), (uintptr_t)&boot_render_step);
    fflush(stdout);

    char cmd[512];
    for (;;) {
        struct pollfd pfds[3];
        nfds_t nfds = 0;
        pfds[nfds++] = (struct pollfd){STDIN_FILENO, POLLIN, 0};
        pfds[nfds++] = (struct pollfd){ctx.listen_fd, POLLIN, 0};
        if (ctx.client_fd >= 0) {
            pfds[nfds++] = (struct pollfd){ctx.client_fd, POLLIN, 0};
        }

        int pr = poll(pfds, nfds, -1);
        if (pr <= 0) continue;

        /* Service UDS accept/messages immediately with zero stdin blocking. */
        if ((pfds[1].revents & POLLIN) ||
            (nfds == 3 && (pfds[2].revents & (POLLIN | POLLHUP | POLLERR)))) {
            keel_hp_poll_once(&ctx, 0);
        }

        if (!(pfds[0].revents & (POLLIN | POLLHUP))) {
            continue;
        }
        if (fgets(cmd, sizeof(cmd), stdin) == NULL) {
            break;
        }

        if (strncmp(cmd, "STEP ", 5) == 0) {
            int64_t delta = strtoll(cmd + 5, NULL, 10);
            uintptr_t fn_ptr = atomic_load_explicit(&ctx.fn_slots[0], memory_order_acquire);
            keel_ui_patch_fn_t fn = (keel_ui_patch_fn_t)fn_ptr;
            int64_t out = fn(&ui_state, delta);
            uint64_t ep = atomic_load_explicit(&ctx.epoch, memory_order_acquire);
            ui_state.preserved_epochs = ep;
            printf("STEP_OK out=%" PRId64 " counter=%" PRId64 " badge=%" PRId64
                   " epoch=%" PRIu64 " unwind_depth=%" PRId64 " patch_pc=0x%" PRIx64
                   " fn_addr=0x%" PRIxPTR "\n",
                   out, ui_state.counter, ui_state.badge_accum, ep,
                   ui_state.last_unwind_depth, ui_state.last_patch_pc, fn_ptr);
            fflush(stdout);
        } else if (strncmp(cmd, "DLOPEN ", 7) == 0) {
            char so_path[256] = {0}, sym_name[128] = {0};
            if (sscanf(cmd + 7, "%255s %127s", so_path, sym_name) == 2) {
                void *h = dlopen(so_path, RTLD_NOW | RTLD_LOCAL);
                void *sym = h ? dlsym(h, sym_name) : NULL;
                if (sym) {
                    atomic_store_explicit(&ctx.fn_slots[0], (uintptr_t)sym, memory_order_release);
                    uint64_t ep = atomic_fetch_add_explicit(&ctx.epoch, 1, memory_order_acq_rel) + 1;
                    if (last_dl_handle) dlclose(last_dl_handle);
                    last_dl_handle = h;
                    printf("DLOPEN_OK epoch=%" PRIu64 " fn_addr=0x%" PRIxPTR "\n", ep, (uintptr_t)sym);
                } else {
                    if (h) dlclose(h);
                    printf("DLOPEN_ERR %s\n", dlerror());
                }
                fflush(stdout);
            }
        } else if (strncmp(cmd, "PIN_SLOT ", 9) == 0) {
            uint32_t slot = (uint32_t)strtoul(cmd + 9, NULL, 10);
            uint32_t sid = keel_hp_pin_slot_scc(&ctx, slot);
            printf("PIN_OK slab_id=%u\n", sid);
            fflush(stdout);
        } else if (strncmp(cmd, "RELEASE_SLAB ", 13) == 0) {
            uint32_t sid = (uint32_t)strtoul(cmd + 13, NULL, 10);
            int destroyed = keel_hp_release_slab_scc(&ctx, sid);
            printf("RELEASE_OK destroyed=%d reclaimed=%u\n", destroyed, ctx.reclaimed_slabs_count);
            fflush(stdout);
        } else if (strncmp(cmd, "AUDIT_MAPS", 10) == 0) {
            int llvm_m = 0, orc_m = 0, rwx_m = 0, rx_m = 0;
            audit_proc_maps(&llvm_m, &orc_m, &rwx_m, &rx_m);
            printf("MAPS llvm=%d orc_rt=%d rwx=%d anon_rx=%d reclaimed=%u\n",
                   llvm_m, orc_m, rwx_m, rx_m, ctx.reclaimed_slabs_count);
            fflush(stdout);
        } else if (strncmp(cmd, "QUIT", 4) == 0) {
            printf("BYE\n");
            fflush(stdout);
            break;
        }
    }

    if (last_dl_handle) dlclose(last_dl_handle);
    keel_hp_shutdown(&ctx, uds_path);
    return 0;
}
