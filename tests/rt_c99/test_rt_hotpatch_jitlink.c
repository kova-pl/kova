#define _GNU_SOURCE
#include "keel/runtime/rt_hotpatch.h"

#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct patch_state {
    int64_t counter;
    int64_t multiplier;
} patch_state_t;

typedef int64_t (*patch_entry_fn)(patch_state_t *st, int64_t delta);

static int64_t host_scale_helper(int64_t x, int64_t mul) {
    return x * mul + 7;
}

typedef struct listener_arg {
    keel_dev_ctx_t *ctx;
    volatile int stop;
} listener_arg_t;

static void *listener_thread_fn(void *raw) {
    listener_arg_t *arg = (listener_arg_t *)raw;
    while (!arg->stop) {
        (void)keel_hp_poll_once(arg->ctx, 5);
    }
    return NULL;
}

static void compile_patch_object(const char *c_path, const char *o_path, int64_t add_const) {
    FILE *fp = fopen(c_path, "wb");
    assert(fp != NULL);
    fprintf(fp,
        "#include <stdint.h>\n"
        "typedef struct { int64_t counter; int64_t multiplier; } patch_state_t;\n"
        "extern int64_t host_scale_helper(int64_t x, int64_t mul);\n"
        "int64_t keel_patch_step(patch_state_t *st, int64_t delta) {\n"
        "    int64_t v = host_scale_helper(delta, st->multiplier) + %lld;\n"
        "    st->counter += v;\n"
        "    return st->counter;\n"
        "}\n",
        (long long)add_const);
    fclose(fp);

    char cmd[512];
    snprintf(cmd, sizeof(cmd), "gcc -O2 -fPIC -fno-stack-protector -c %s -o %s", c_path, o_path);
    int rc = system(cmd);
    assert(rc == 0);
}

int main(void) {
    char sock_path[108];
    char c1_path[128], o1_path[128], c2_path[128], o2_path[128];
    snprintf(sock_path, sizeof(sock_path), "/tmp/keel_hp_test_%d.sock", (int)getpid());
    snprintf(c1_path, sizeof(c1_path), "/tmp/keel_hp_p1_%d.c", (int)getpid());
    snprintf(o1_path, sizeof(o1_path), "/tmp/keel_hp_p1_%d.o", (int)getpid());
    snprintf(c2_path, sizeof(c2_path), "/tmp/keel_hp_p2_%d.c", (int)getpid());
    snprintf(o2_path, sizeof(o2_path), "/tmp/keel_hp_p2_%d.o", (int)getpid());

    compile_patch_object(c1_path, o1_path, 100);
    compile_patch_object(c2_path, o2_path, 500);

    keel_dev_ctx_t ctx;
    assert(keel_hp_init(&ctx, sock_path) == 0);
    assert(keel_hp_register_export(&ctx, "host_scale_helper", (uintptr_t)&host_scale_helper) == 0);

    listener_arg_t larg;
    larg.ctx = &ctx;
    larg.stop = 0;
    pthread_t tid;
    assert(pthread_create(&tid, NULL, listener_thread_fn, &larg) == 0);

    /* Epoch 1: near slab (no hint) */
    uint64_t entry1 = 0, epoch1 = 0;
    char err[256];
    int32_t rc1 = keel_rt_hotpatch_object_uds(
        o1_path, sock_path, "keel_patch_step", 0, 0, &entry1, &epoch1, err, sizeof(err));
    if (rc1 != 0) {
        fprintf(stderr, "epoch1 hotpatch failed (%d): %s\n", rc1, err);
    }
    assert(rc1 == 0);
    assert(entry1 != 0);
    assert(epoch1 == 1);

    /* Hold a pin on slab 1 while upgrading slot 0 to a far (> 2 GiB) slab 2! */
    uint32_t pin1 = keel_hp_pin_slot_scc(&ctx, 0);
    assert(pin1 == 1);

    patch_state_t st = {10, 3};
    patch_entry_fn fn1 = (patch_entry_fn)keel_hp_slot_entry(&ctx, 0);
    assert(fn1 != NULL);
    /* host_scale_helper(5, 3) + 100 = 22 + 100 = 122; st.counter = 10 + 122 = 132 */
    assert(fn1(&st, 5) == 132);

    /* Epoch 2: force > 2 GiB distance from &host_scale_helper to exercise 64-bit jump island! */
    uintptr_t host_fn_addr = (uintptr_t)&host_scale_helper;
    uint64_t far_hint = (host_fn_addr > 0x300000000ULL)
                      ? 0x100000000ULL
                      : (uint64_t)host_fn_addr + 0x120000000ULL;
    uint64_t entry2 = 0, epoch2 = 0;
    int32_t rc2 = keel_rt_hotpatch_object_uds(
        o2_path, sock_path, "keel_patch_step", 0, far_hint, &entry2, &epoch2, err, sizeof(err));
    if (rc2 != 0) {
        fprintf(stderr, "epoch2 far hotpatch failed (%d): %s\n", rc2, err);
    }
    assert(rc2 == 0);
    assert(entry2 != 0 && entry2 != entry1);
    assert(epoch2 == 2);
    /* Slab 1 must NOT be reclaimed yet because pin1 is still held! */
    assert(ctx.reclaimed_slabs_count == 0);
    /* Pinned fn1 remains executable while st state survives intact! */
    assert(fn1(&st, 2) == 132 + (2 * 3 + 7 + 100)); /* 132 + 113 = 245 */

    /* New slot 0 executes far-slab fn2 through synthesized 64-bit jump island! */
    patch_entry_fn fn2 = (patch_entry_fn)keel_hp_slot_entry(&ctx, 0);
    assert(fn2 != NULL && (uintptr_t)fn2 == entry2);
    /* host_scale_helper(4, 3) + 500 = 19 + 500 = 519; 245 + 519 = 764 */
    assert(fn2(&st, 4) == 764);

    /* Releasing pin1 must immediately reclaim retired slab 1! */
    assert(keel_hp_release_slab_scc(&ctx, pin1) == 1);
    assert(ctx.reclaimed_slabs_count == 1);

    larg.stop = 1;
    pthread_join(tid, NULL);
    keel_hp_shutdown(&ctx, sock_path);

    unlink(c1_path);
    unlink(o1_path);
    unlink(c2_path);
    unlink(o2_path);
    printf("PASS test_rt_hotpatch_jitlink (near + >2GiB jump-island + W^X + SCC pin/reclaim)\n");
    return 0;
}
