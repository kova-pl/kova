#ifdef NDEBUG
#undef NDEBUG
#endif

#include "keel/runtime/rt_hotpatch.h"

#include <assert.h>
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

typedef struct {
    uint64_t total_bytes;
    uint64_t page_size;
    uint64_t addr_hint;
} v1_reserve_req_t;

typedef struct {
    uint32_t status;
    uint32_t slab_id;
    uint64_t remote_base;
} v1_reserve_resp_t;

typedef struct {
    uint32_t slab_id;
    uint32_t slot_index;
    uint64_t entry_addr;
    uint64_t eh_frame_addr;
    uint64_t eh_frame_size;
    uint32_t num_segs;
    uint32_t pad;
} v1_commit_meta_t;

typedef struct {
    uint32_t status;
    uint32_t pad;
    uint64_t active_epoch;
} v1_commit_ack_t;

static int g_register_frame_calls = 0;
static int g_deregister_frame_calls = 0;
static const void *g_last_registered_frame = NULL;
static const void *g_last_deregistered_frame = NULL;

#if defined(__GNUC__) || defined(__clang__)
void __register_frame(const void *begin) {
    g_register_frame_calls++;
    g_last_registered_frame = begin;
}

void __deregister_frame(const void *begin) {
    g_deregister_frame_calls++;
    g_last_deregistered_frame = begin;
}
#endif

static keel_dev_ctx_t g_ctx;
static char g_sock_path[96];
static size_t g_page = 0;

static void write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = write(fd, p + sent, len - sent);
        assert(n > 0);
        sent += (size_t)n;
    }
}

static int read_all(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, p + got, len - got, 0);
        if (n <= 0) return -1;
        got += (size_t)n;
    }
    return 0;
}

static int dial_and_accept(void) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    strcpy(addr.sun_path, g_sock_path);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    assert(fd >= 0);
    int sndbuf = 256 * 1024;
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));
    assert(connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0);
    assert(keel_hp_poll_once(&g_ctx, 1000) == 0);
    assert(g_ctx.client_fd >= 0);
    return fd;
}

static v1_reserve_resp_t reserve_slab(int fd, size_t total_bytes) {
    keel_hp_msg_hdr_t hdr = {
        .magic = KEEL_HP_MAGIC,
        .opcode = KEEL_HP_OP_RESERVE_SLAB,
        .reserved = 0,
        .payload_len = (uint32_t)sizeof(v1_reserve_req_t),
    };
    v1_reserve_req_t req = {
        .total_bytes = total_bytes,
        .page_size = g_page,
        .addr_hint = 0,
    };
    v1_reserve_resp_t resp;
    memset(&resp, 0, sizeof(resp));
    write_all(fd, &hdr, sizeof(hdr));
    write_all(fd, &req, sizeof(req));
    assert(keel_hp_poll_once(&g_ctx, 1000) == 1);
    assert(read_all(fd, &resp, sizeof(resp)) == 0);
    assert(resp.status == 0 && resp.slab_id != 0 && resp.remote_base != 0);
    assert(g_ctx.in_flight_slab_id == resp.slab_id);
    return resp;
}

static void fill_return_imm(uint8_t *buf, uint8_t ret_val) {
#if defined(__x86_64__)
    const uint8_t code[] = {0xb8, ret_val, 0x00, 0x00, 0x00, 0xc3};
    memcpy(buf, code, sizeof(code));
#elif defined(__aarch64__)
    uint32_t code[2] = {0x52800000u | ((uint32_t)ret_val << 5), 0xd65f03c0u};
    memcpy(buf, code, sizeof(code));
#else
    buf[0] = ret_val;
#endif
}

static int call_entry_if_supported(uintptr_t entry, int expected) {
#if defined(__x86_64__) || defined(__aarch64__)
    int (*fn)(void) = (int (*)(void))entry;
    return fn() == expected;
#else
    (void)entry;
    (void)expected;
    return 1;
#endif
}

static size_t count_active_slabs(void) {
    size_t count = 0;
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (g_ctx.slabs[i].active) count++;
    }
    return count;
}

static const keel_hp_slab_t *find_slab_by_id(uint32_t slab_id) {
    for (size_t i = 0; i < KEEL_HP_MAX_SLABS; ++i) {
        if (g_ctx.slabs[i].active && g_ctx.slabs[i].slab_id == slab_id) {
            return &g_ctx.slabs[i];
        }
    }
    return NULL;
}

static void assert_rejected_and_rolled_back(int fd, uint32_t bad_slab_id, uint32_t slot_index,
                                            uintptr_t prev_entry, uint64_t prev_epoch,
                                            size_t prev_active_slabs, int prev_reg_calls,
                                            int prev_ret_val) {
    assert(keel_hp_poll_once(&g_ctx, 1000) == -1);
    assert(g_ctx.client_fd == -1);
    assert(g_ctx.in_flight_slab_id == 0);
    assert(find_slab_by_id(bad_slab_id) == NULL);
    assert(count_active_slabs() == prev_active_slabs);
    assert(atomic_load(&g_ctx.epoch) == prev_epoch);
    assert(keel_hp_slot_entry(&g_ctx, slot_index) == prev_entry);
    assert(g_register_frame_calls == prev_reg_calls);
    if (prev_entry != 0) {
        assert(call_entry_if_supported(prev_entry, prev_ret_val));
    }
    v1_commit_ack_t ack;
    assert(read_all(fd, &ack, sizeof(ack)) < 0);
    close(fd);
}

static void send_commit_frame_with_reserved(int fd, uint16_t reserved, uint32_t payload_len,
                                            const v1_commit_meta_t *meta,
                                            const keel_hp_seg_desc_t *segs, size_t segs_count,
                                            const uint8_t *slab_bytes, size_t slab_len,
                                            const uint8_t *extra_bytes, size_t extra_len) {
    keel_hp_msg_hdr_t hdr = {
        .magic = KEEL_HP_MAGIC,
        .opcode = KEEL_HP_OP_COMMIT_SLAB,
        .reserved = reserved,
        .payload_len = payload_len,
    };
    write_all(fd, &hdr, sizeof(hdr));
    if (meta) write_all(fd, meta, sizeof(*meta));
    if (segs && segs_count > 0) write_all(fd, segs, segs_count * sizeof(*segs));
    if (slab_bytes && slab_len > 0) write_all(fd, slab_bytes, slab_len);
    if (extra_bytes && extra_len > 0) write_all(fd, extra_bytes, extra_len);
}

static void send_commit_frame(int fd, uint32_t payload_len, const v1_commit_meta_t *meta,
                              const keel_hp_seg_desc_t *segs, size_t segs_count,
                              const uint8_t *slab_bytes, size_t slab_len,
                              const uint8_t *extra_bytes, size_t extra_len) {
    send_commit_frame_with_reserved(fd, 0, payload_len, meta, segs, segs_count, slab_bytes,
                                    slab_len, extra_bytes, extra_len);
}

/* Darwin registers each FDE separately. Model one length-prefixed FDE
 * with a nonzero CIE pointer, followed by the zero terminator from calloc. */
static void fill_mock_fde(uint8_t *dst) {
    const uint32_t frame[] = {12, 4, 0, 0};
    memcpy(dst, frame, sizeof(frame));
}

static void test_valid_commit_with_unwind(uintptr_t *out_entry, uint32_t *out_slab_id) {
    int fd = dial_and_accept();
    size_t total_bytes = 2 * g_page;
    v1_reserve_resp_t r = reserve_slab(fd, total_bytes);

    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 11);
    fill_mock_fde(image + g_page + 64);

    keel_hp_seg_desc_t segs[2] = {
        {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
        {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
    };
    v1_commit_meta_t meta = {
        .slab_id = r.slab_id,
        .slot_index = 7,
        .entry_addr = r.remote_base,
        .eh_frame_addr = r.remote_base + g_page + 64,
        .eh_frame_size = 96,
        .num_segs = 2,
        .pad = 0,
    };
    uint32_t payload_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes);
    int reg_before = g_register_frame_calls;

    send_commit_frame(fd, payload_len, &meta, segs, 2, image, total_bytes, NULL, 0);
    assert(keel_hp_poll_once(&g_ctx, 1000) == 1);

    v1_commit_ack_t ack;
    assert(read_all(fd, &ack, sizeof(ack)) == 0);
    assert(ack.status == 0 && ack.active_epoch == 1);
    assert(atomic_load(&g_ctx.epoch) == 1);
    assert(g_ctx.in_flight_slab_id == 0);
    assert(keel_hp_slot_entry(&g_ctx, 7) == (uintptr_t)r.remote_base);
    assert(call_entry_if_supported(keel_hp_slot_entry(&g_ctx, 7), 11));

    const keel_hp_slab_t *slab = find_slab_by_id(r.slab_id);
    assert(slab != NULL && slab->committed == 1);
    assert(slab->eh_frame_addr == (uintptr_t)(r.remote_base + g_page + 64));
    assert(slab->eh_frame_size == 96);
#if defined(__GNUC__) || defined(__clang__)
    assert(g_register_frame_calls == reg_before + 1);
    assert(g_last_registered_frame == (const void *)(uintptr_t)meta.eh_frame_addr);
#else
    (void)reg_before;
#endif

    *out_entry = (uintptr_t)r.remote_base;
    *out_slab_id = r.slab_id;
    free(image);
    close(fd);
    assert(keel_hp_poll_once(&g_ctx, 1000) == -1);
}

static void test_valid_commit_without_unwind(uintptr_t *out_entry, uint32_t *out_slab_id) {
    int fd = dial_and_accept();
    size_t total_bytes = g_page;
    v1_reserve_resp_t r = reserve_slab(fd, total_bytes);

    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 22);

    keel_hp_seg_desc_t segs[1] = {
        {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
    };
    v1_commit_meta_t meta = {
        .slab_id = r.slab_id,
        .slot_index = 7,
        .entry_addr = r.remote_base,
        .eh_frame_addr = 0,
        .eh_frame_size = 0,
        .num_segs = 1,
        .pad = 0,
    };
    uint32_t payload_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes);
    int reg_before = g_register_frame_calls;

    send_commit_frame(fd, payload_len, &meta, segs, 1, image, total_bytes, NULL, 0);
    assert(keel_hp_poll_once(&g_ctx, 1000) == 1);

    v1_commit_ack_t ack;
    assert(read_all(fd, &ack, sizeof(ack)) == 0);
    assert(ack.status == 0 && ack.active_epoch == 2);
    assert(atomic_load(&g_ctx.epoch) == 2);
    assert(g_ctx.in_flight_slab_id == 0);
    assert(keel_hp_slot_entry(&g_ctx, 7) == (uintptr_t)r.remote_base);
    assert(call_entry_if_supported(keel_hp_slot_entry(&g_ctx, 7), 22));
    assert(g_register_frame_calls == reg_before);

    const keel_hp_slab_t *slab = find_slab_by_id(r.slab_id);
    assert(slab != NULL && slab->committed == 1);
    assert(slab->eh_frame_addr == 0 && slab->eh_frame_size == 0);

    *out_entry = (uintptr_t)r.remote_base;
    *out_slab_id = r.slab_id;
    free(image);
    close(fd);
    assert(keel_hp_poll_once(&g_ctx, 1000) == -1);
}

static void test_valid_multistage_rx_ro_rw_commit(uintptr_t *out_entry, uint32_t *out_slab_id) {
    int fd = dial_and_accept();
    size_t total_bytes = 3 * g_page;
    v1_reserve_resp_t r = reserve_slab(fd, total_bytes);

    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 33);
    fill_mock_fde(image + g_page + 32);
    uint32_t initial_rw_val = 0x12345678u;
    memcpy(image + 2 * g_page, &initial_rw_val, sizeof(initial_rw_val));

    keel_hp_seg_desc_t segs[3] = {
        {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
        {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
        {.page_offset = 2 * g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RW, .pad = 0},
    };
    v1_commit_meta_t meta = {
        .slab_id = r.slab_id,
        .slot_index = 7,
        .entry_addr = r.remote_base,
        .eh_frame_addr = r.remote_base + g_page + 32,
        .eh_frame_size = 64,
        .num_segs = 3,
        .pad = 0,
    };
    uint32_t payload_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes);
    int reg_before = g_register_frame_calls;

    send_commit_frame(fd, payload_len, &meta, segs, 3, image, total_bytes, NULL, 0);
    assert(keel_hp_poll_once(&g_ctx, 1000) == 1);

    v1_commit_ack_t ack;
    assert(read_all(fd, &ack, sizeof(ack)) == 0);
    assert(ack.status == 0 && ack.active_epoch == 3);
    assert(atomic_load(&g_ctx.epoch) == 3);
    assert(g_ctx.in_flight_slab_id == 0);
    assert(keel_hp_slot_entry(&g_ctx, 7) == (uintptr_t)r.remote_base);
    assert(call_entry_if_supported(keel_hp_slot_entry(&g_ctx, 7), 33));

    /* Verify RW data segment remains readable and writable. */
    uint32_t *rw_cell = (uint32_t *)(uintptr_t)(r.remote_base + 2 * g_page);
    assert(*rw_cell == 0x12345678u);
    *rw_cell = 0x87654321u;
    assert(*rw_cell == 0x87654321u);

    const keel_hp_slab_t *slab = find_slab_by_id(r.slab_id);
    assert(slab != NULL && slab->committed == 1);
    assert(slab->eh_frame_addr == (uintptr_t)(r.remote_base + g_page + 32));
    assert(slab->eh_frame_size == 64);
#if defined(__GNUC__) || defined(__clang__)
    assert(g_register_frame_calls == reg_before + 1);
    assert(g_last_registered_frame == (const void *)(uintptr_t)meta.eh_frame_addr);
#else
    (void)reg_before;
#endif

    *out_entry = (uintptr_t)r.remote_base;
    *out_slab_id = r.slab_id;
    free(image);
    close(fd);
    assert(keel_hp_poll_once(&g_ctx, 1000) == -1);
}

static void test_invalid_payload_lengths(uintptr_t prev_entry, uint64_t prev_epoch,
                                         size_t prev_active_slabs, int prev_ret_val) {
    size_t total_bytes = 2 * g_page;
    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 99);

    /* 1. payload_len shorter than sizeof(meta) */
    {
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;
        send_commit_frame(fd, (uint32_t)(sizeof(v1_commit_meta_t) - 1), NULL, NULL, 0, NULL, 0,
                          NULL, 0);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch,
                                        prev_active_slabs, reg_before, prev_ret_val);
    }

    /* 2. payload_len shorter than sizeof(meta) + segs */
    {
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;
        v1_commit_meta_t meta = {
            .slab_id = r.slab_id,
            .slot_index = 7,
            .entry_addr = r.remote_base,
            .eh_frame_addr = 0,
            .eh_frame_size = 0,
            .num_segs = 2,
            .pad = 0,
        };
        uint32_t short_len = (uint32_t)(sizeof(meta) + sizeof(keel_hp_seg_desc_t));
        send_commit_frame(fd, short_len, &meta, NULL, 0, NULL, 0, NULL, 0);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch,
                                        prev_active_slabs, reg_before, prev_ret_val);
    }

    /* 3. payload_len 1 byte shorter than full frame (meta + segs + total_bytes) */
    {
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;
        keel_hp_seg_desc_t segs[2] = {
            {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
            {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
        };
        v1_commit_meta_t meta = {
            .slab_id = r.slab_id,
            .slot_index = 7,
            .entry_addr = r.remote_base,
            .eh_frame_addr = 0,
            .eh_frame_size = 0,
            .num_segs = 2,
            .pad = 0,
        };
        uint32_t bad_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes - 1);
        send_commit_frame(fd, bad_len, &meta, segs, 2, image, total_bytes - 1, NULL, 0);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch,
                                        prev_active_slabs, reg_before, prev_ret_val);
    }

    /* 4. payload_len 1 byte longer than full frame (trailing garbage) */
    {
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;
        keel_hp_seg_desc_t segs[2] = {
            {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
            {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
        };
        v1_commit_meta_t meta = {
            .slab_id = r.slab_id,
            .slot_index = 7,
            .entry_addr = r.remote_base,
            .eh_frame_addr = 0,
            .eh_frame_size = 0,
            .num_segs = 2,
            .pad = 0,
        };
        uint8_t extra = 0xee;
        uint32_t bad_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes + 1);
        send_commit_frame(fd, bad_len, &meta, segs, 2, image, total_bytes, &extra, 1);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch,
                                        prev_active_slabs, reg_before, prev_ret_val);
    }

    free(image);
}

static void test_invalid_unwind_and_entry_ranges(uintptr_t prev_entry, uint64_t prev_epoch,
                                                 size_t prev_active_slabs, int prev_ret_val) {
    size_t total_bytes = 2 * g_page;
    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 77);

    keel_hp_seg_desc_t segs[2] = {
        {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
        {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
    };
    uint32_t full_len = (uint32_t)(sizeof(v1_commit_meta_t) + sizeof(segs) + total_bytes);

    struct {
        const char *name;
        int mode;
    } cases[] = {
        {"eh_frame_addr==0 with non-zero size", 0},
        {"eh_frame_addr!=0 with zero size", 1},
        {"eh_frame outside slab", 2},
        {"eh_frame crosses two contiguous validated segments", 3},
        {"eh_frame_size overflows uint64", 4},
        {"eh_frame extends 1 byte past segment end", 5},
        {"entry_addr in RO segment (not RX)", 6},
    };

    uint8_t stack_buf[64] = {0};

    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;
        v1_commit_meta_t meta = {
            .slab_id = r.slab_id,
            .slot_index = 7,
            .entry_addr = r.remote_base,
            .eh_frame_addr = 0,
            .eh_frame_size = 0,
            .num_segs = 2,
            .pad = 0,
        };
        switch (cases[i].mode) {
        case 0:
            meta.eh_frame_addr = 0;
            meta.eh_frame_size = 32;
            break;
        case 1:
            meta.eh_frame_addr = r.remote_base + g_page;
            meta.eh_frame_size = 0;
            break;
        case 2:
            meta.eh_frame_addr = (uint64_t)(uintptr_t)stack_buf;
            meta.eh_frame_size = sizeof(stack_buf);
            break;
        case 3:
            /* Starts near end of seg[0] and crosses into seg[1]. */
            meta.eh_frame_addr = r.remote_base + g_page - 16;
            meta.eh_frame_size = 32;
            break;
        case 4:
            meta.eh_frame_addr = r.remote_base + g_page + 16;
            meta.eh_frame_size = UINT64_MAX;
            break;
        case 5:
            meta.eh_frame_addr = r.remote_base + g_page;
            meta.eh_frame_size = g_page + 1;
            break;
        case 6:
            meta.entry_addr = r.remote_base + g_page;
            meta.eh_frame_addr = r.remote_base + g_page + 16;
            meta.eh_frame_size = 32;
            break;
        }
        send_commit_frame(fd, full_len, &meta, segs, 2, image, total_bytes, NULL, 0);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch,
                                        prev_active_slabs, reg_before, prev_ret_val);
    }

    free(image);
}

static void test_invalid_segment_layouts_and_metadata(uintptr_t prev_entry, uint64_t prev_epoch,
                                                      size_t prev_active_slabs, int prev_ret_val) {
    size_t max_bytes = 3 * g_page;
    uint8_t *image = calloc(1, max_bytes);
    assert(image != NULL);
    fill_return_imm(image, 88);

    for (int mode = 0; mode < 11; ++mode) {
        size_t total_bytes = (mode == 7) ? (3 * g_page) : (2 * g_page);
        int fd = dial_and_accept();
        v1_reserve_resp_t r = reserve_slab(fd, total_bytes);
        int reg_before = g_register_frame_calls;

        uint16_t hdr_reserved = 0;
        keel_hp_seg_desc_t segs[3];
        memset(segs, 0, sizeof(segs));
        uint32_t num_segs = 2;
        segs[0] = (keel_hp_seg_desc_t){
            .page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0};
        segs[1] = (keel_hp_seg_desc_t){
            .page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0};

        v1_commit_meta_t meta = {
            .slab_id = r.slab_id,
            .slot_index = 7,
            .entry_addr = r.remote_base,
            .eh_frame_addr = 0,
            .eh_frame_size = 0,
            .num_segs = num_segs,
            .pad = 0,
        };

        switch (mode) {
        case 0: /* non-zero header reserved */
            hdr_reserved = 1;
            break;
        case 1: /* non-zero meta.pad */
            meta.pad = 1;
            break;
        case 2: /* non-zero seg.pad */
            segs[1].pad = 1;
            break;
        case 3: /* invalid prot_kind below RO (0) */
            segs[1].prot_kind = 0;
            break;
        case 4: /* invalid prot_kind above RX (4) */
            segs[1].prot_kind = 4;
            break;
        case 5: /* incomplete trailing coverage (leaves second page uncovered) */
            num_segs = 1;
            meta.num_segs = 1;
            break;
        case 6: /* leading gap (starts at page 1 instead of 0) */
            num_segs = 1;
            meta.num_segs = 1;
            segs[0].page_offset = g_page;
            meta.entry_addr = r.remote_base + g_page;
            break;
        case 7: /* middle gap between segments */
            segs[1].page_offset = 2 * g_page;
            break;
        case 8: /* overlapping duplicate page ownership (RX + RW on page 0) */
            segs[1].page_offset = 0;
            segs[1].page_bytes = g_page;
            segs[1].prot_kind = KEEL_HP_PROT_RW;
            break;
        case 9: /* partial overlap ([0, 2*page) RX and [page, 2*page) RW) */
            segs[0].page_bytes = 2 * g_page;
            segs[1].page_offset = g_page;
            segs[1].page_bytes = g_page;
            segs[1].prot_kind = KEEL_HP_PROT_RW;
            break;
        case 10: /* out-of-order segments ([page, 2*page) RO before [0, page) RX) */
            segs[0] = (keel_hp_seg_desc_t){.page_offset = g_page,
                                           .page_bytes = g_page,
                                           .prot_kind = KEEL_HP_PROT_RO,
                                           .pad = 0};
            segs[1] = (keel_hp_seg_desc_t){
                .page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0};
            break;
        }

        uint32_t payload_len =
            (uint32_t)(sizeof(meta) + (size_t)num_segs * sizeof(keel_hp_seg_desc_t) + total_bytes);
        send_commit_frame_with_reserved(fd, hdr_reserved, payload_len, &meta, segs, num_segs, image,
                                        total_bytes, NULL, 0);
        assert_rejected_and_rolled_back(fd, r.slab_id, 7, prev_entry, prev_epoch, prev_active_slabs,
                                        reg_before, prev_ret_val);
    }

    free(image);
}

static void test_reconnect_and_commit_after_failures(uintptr_t prev_entry, uint32_t prev_slab_id) {
    /* Pin the previously committed slab so it remains valid during replacement. */
    uint32_t pinned_id = keel_hp_pin_slot_scc(&g_ctx, 7);
    assert(pinned_id == prev_slab_id);

    int fd = dial_and_accept();
    size_t total_bytes = 3 * g_page;
    v1_reserve_resp_t r = reserve_slab(fd, total_bytes);

    uint8_t *image = calloc(1, total_bytes);
    assert(image != NULL);
    fill_return_imm(image, 42);
    fill_mock_fde(image + g_page);

    keel_hp_seg_desc_t segs[3] = {
        {.page_offset = 0, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RX, .pad = 0},
        {.page_offset = g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RO, .pad = 0},
        {.page_offset = 2 * g_page, .page_bytes = g_page, .prot_kind = KEEL_HP_PROT_RW, .pad = 0},
    };
    /* Exact full-segment unwind interval should be accepted alongside RW data. */
    v1_commit_meta_t meta = {
        .slab_id = r.slab_id,
        .slot_index = 7,
        .entry_addr = r.remote_base,
        .eh_frame_addr = r.remote_base + g_page,
        .eh_frame_size = g_page,
        .num_segs = 3,
        .pad = 0,
    };
    uint32_t payload_len = (uint32_t)(sizeof(meta) + sizeof(segs) + total_bytes);
    int reg_before = g_register_frame_calls;

    send_commit_frame(fd, payload_len, &meta, segs, 3, image, total_bytes, NULL, 0);
    assert(keel_hp_poll_once(&g_ctx, 1000) == 1);

    v1_commit_ack_t ack;
    assert(read_all(fd, &ack, sizeof(ack)) == 0);
    assert(ack.status == 0 && ack.active_epoch == 4);
    assert(atomic_load(&g_ctx.epoch) == 4);
    assert(keel_hp_slot_entry(&g_ctx, 7) == (uintptr_t)r.remote_base);
    assert(call_entry_if_supported(keel_hp_slot_entry(&g_ctx, 7), 42));
    /* Old pinned version stays valid until released. */
    assert(call_entry_if_supported(prev_entry, 33));
#if defined(__GNUC__) || defined(__clang__)
    assert(g_register_frame_calls == reg_before + 1);
    assert(g_last_registered_frame == (const void *)(uintptr_t)meta.eh_frame_addr);
#else
    (void)reg_before;
#endif

    assert(keel_hp_release_slab_scc(&g_ctx, pinned_id) == 1);
    assert(find_slab_by_id(pinned_id) == NULL);

    free(image);
    close(fd);
    assert(keel_hp_poll_once(&g_ctx, 1000) == -1);
}

int main(void) {
    alarm(20);
    signal(SIGPIPE, SIG_IGN);
    g_page = (size_t)sysconf(_SC_PAGESIZE);
    assert(g_page > 0);
    snprintf(g_sock_path, sizeof(g_sock_path), "/tmp/kova-hp1-commit-%d.sock", getpid());

    assert(keel_hp_init(&g_ctx, g_sock_path) == 0);

    uintptr_t entry1 = 0;
    uint32_t slab1 = 0;
    test_valid_commit_with_unwind(&entry1, &slab1);

    uintptr_t entry2 = 0;
    uint32_t slab2 = 0;
    test_valid_commit_without_unwind(&entry2, &slab2);
    /* slab1 was retired and reclaimed when slab2 replaced it. */
    assert(find_slab_by_id(slab1) == NULL);
#if defined(__GNUC__) || defined(__clang__)
    assert(g_deregister_frame_calls == 1);
    assert(g_last_deregistered_frame != NULL);
#endif

    uintptr_t entry3 = 0;
    uint32_t slab3 = 0;
    test_valid_multistage_rx_ro_rw_commit(&entry3, &slab3);
    assert(find_slab_by_id(slab2) == NULL);

    size_t active_before = count_active_slabs();
    assert(active_before == 1);

    test_invalid_payload_lengths(entry3, 3, active_before, 33);
    test_invalid_unwind_and_entry_ranges(entry3, 3, active_before, 33);
    test_invalid_segment_layouts_and_metadata(entry3, 3, active_before, 33);
    test_reconnect_and_commit_after_failures(entry3, slab3);

    keel_hp_shutdown(&g_ctx, g_sock_path);
    char lock_path[sizeof(g_sock_path) + 8];
    snprintf(lock_path, sizeof(lock_path), "%s.lock", g_sock_path);
    unlink(lock_path);

    printf("KLHP v1 COMMIT_SLAB validation OK (page=%zu, reg=%d, dereg=%d)\n", g_page,
           g_register_frame_calls, g_deregister_frame_calls);
    return 0;
}
