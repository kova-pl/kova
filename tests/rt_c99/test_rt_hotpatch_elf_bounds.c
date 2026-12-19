#define _POSIX_C_SOURCE 200809L

#include "hotpatch_reloc_core.h"

#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

typedef struct test_elf_buf {
    uint8_t *data;
    size_t len;
    size_t cap;
} test_elf_buf_t;

static void buf_init(test_elf_buf_t *b) {
    memset(b, 0, sizeof(*b));
}

static void buf_free(test_elf_buf_t *b) {
    free(b->data);
    memset(b, 0, sizeof(*b));
}

static size_t buf_append(test_elf_buf_t *b, const void *src, size_t n) {
    if (b->len + n > b->cap) {
        size_t new_cap = b->cap ? b->cap * 2 : 512;
        while (new_cap < b->len + n) new_cap *= 2;
        uint8_t *next = (uint8_t *)realloc(b->data, new_cap);
        assert(next != NULL);
        b->data = next;
        b->cap = new_cap;
    }
    size_t off = b->len;
    if (n > 0) {
        if (src) {
            memcpy(b->data + off, src, n);
        } else {
            memset(b->data + off, 0, n);
        }
        b->len += n;
    }
    return off;
}

static void buf_align(test_elf_buf_t *b, size_t a) {
    size_t rem = b->len % a;
    if (rem != 0) buf_append(b, NULL, a - rem);
}

static void write_file(const char *path, const uint8_t *data, size_t len) {
    FILE *fp = fopen(path, "wb");
    assert(fp != NULL);
    assert(fwrite(data, 1, len, fp) == len);
    assert(fclose(fp) == 0);
}

typedef struct mock_server {
    int listen_fd;
    pid_t pid;
    char sock_path[108];
} mock_server_t;

static void mock_server_start(
    mock_server_t *srv,
    uint64_t remote_base,
    uint64_t export_addr,
    uint32_t expected_segs)
{
    static int seq = 0;
    memset(srv, 0, sizeof(*srv));
    snprintf(srv->sock_path, sizeof(srv->sock_path),
             "/tmp/kova_r12_elf_bounds_%d_%d.sock", (int)getpid(), ++seq);
    unlink(srv->sock_path);

    int lfd = socket(AF_UNIX, SOCK_STREAM, 0);
    assert(lfd >= 0);
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    assert(strlen(srv->sock_path) < sizeof(addr.sun_path));
    memcpy(addr.sun_path, srv->sock_path, strlen(srv->sock_path));
    assert(bind(lfd, (const struct sockaddr *)&addr, sizeof(addr)) == 0);
    assert(listen(lfd, 4) == 0);

    pid_t pid = fork();
    assert(pid >= 0);
    if (pid == 0) {
        int cfd = accept(lfd, NULL, NULL);
        if (cfd < 0) _exit(10);

        /* Step 1: QUERY_SYMBOLS */
        keel_hp_wire_hdr_t hdr;
        if (keel_hp_recv_all(cfd, &hdr, sizeof(hdr)) != 0) _exit(11);
        if (hdr.magic != KEEL_HP_MAGIC || hdr.opcode != KEEL_HP_OP_QUERY_SYMBOLS ||
            hdr.payload_len != 0) _exit(12);
        uint32_t exp_count = 1;
        keel_hp_wire_export_t exp;
        memset(&exp, 0, sizeof(exp));
        snprintf(exp.name, sizeof(exp.name), "%s", "host_helper");
        exp.addr = export_addr;
        if (keel_hp_send_all(cfd, &exp_count, sizeof(exp_count)) != 0 ||
            keel_hp_send_all(cfd, &exp, sizeof(exp)) != 0) _exit(13);

        /* Step 2: RESERVE_SLAB */
        struct {
            uint64_t total_bytes;
            uint64_t page_size;
            uint64_t addr_hint;
        } rreq;
        if (keel_hp_recv_all(cfd, &hdr, sizeof(hdr)) != 0) _exit(14);
        if (hdr.magic != KEEL_HP_MAGIC || hdr.opcode != KEEL_HP_OP_RESERVE_SLAB ||
            hdr.payload_len != sizeof(rreq)) _exit(15);
        if (keel_hp_recv_all(cfd, &rreq, sizeof(rreq)) != 0) _exit(16);
        if (rreq.page_size != 4096u || rreq.total_bytes == 0 ||
            rreq.total_bytes > KEEL_HP_BYTE_LIMIT) _exit(17);

        struct {
            uint32_t status;
            uint32_t slab_id;
            uint64_t remote_base;
        } rresp;
        rresp.status = 0;
        rresp.slab_id = 1;
        rresp.remote_base = remote_base;
        if (keel_hp_send_all(cfd, &rresp, sizeof(rresp)) != 0) _exit(18);

        /* Step 3: COMMIT_SLAB */
        keel_hp_commit_meta_t cmeta;
        if (keel_hp_recv_all(cfd, &hdr, sizeof(hdr)) != 0) _exit(19);
        if (hdr.magic != KEEL_HP_MAGIC || hdr.opcode != KEEL_HP_OP_COMMIT_SLAB) _exit(20);
        if (keel_hp_recv_all(cfd, &cmeta, sizeof(cmeta)) != 0) _exit(21);
        if (cmeta.num_segs != expected_segs) _exit(22);

        size_t seg_bytes = (size_t)cmeta.num_segs * sizeof(keel_hp_wire_seg_t);
        keel_hp_wire_seg_t segs[3];
        if (keel_hp_recv_all(cfd, segs, seg_bytes) != 0) _exit(23);
        if (hdr.payload_len != (uint32_t)(sizeof(cmeta) + seg_bytes + rreq.total_bytes)) _exit(24);

        uint8_t *slab = (uint8_t *)malloc((size_t)rreq.total_bytes);
        if (!slab) _exit(25);
        if (keel_hp_recv_all(cfd, slab, (size_t)rreq.total_bytes) != 0) {
            free(slab);
            _exit(26);
        }
        free(slab);

        struct {
            uint32_t status;
            uint32_t pad;
            uint64_t active_epoch;
        } cack;
        cack.status = 0;
        cack.pad = 0;
        cack.active_epoch = 42;
        if (keel_hp_send_all(cfd, &cack, sizeof(cack)) != 0) _exit(27);

        close(cfd);
        close(lfd);
        _exit(0);
    }

    srv->listen_fd = lfd;
    srv->pid = pid;
}

static void mock_server_finish(mock_server_t *srv) {
    int status = 0;
    assert(waitpid(srv->pid, &status, 0) == srv->pid);
    assert(WIFEXITED(status) && WEXITSTATUS(status) == 0);
    close(srv->listen_fd);
    unlink(srv->sock_path);
}

/*
 * Build a minimal valid ELF64 x86_64 ET_REL object:
 *  0: SHT_NULL
 *  1: .text     (SHF_ALLOC | SHF_EXECINSTR, 16 bytes, align 16)
 *  2: .rodata   (SHF_ALLOC, 8 bytes, align 8)
 *  3: .data     (SHF_ALLOC | SHF_WRITE, 4 bytes, align 1)
 *  4: .bss      (SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 8192 bytes, align 0)
 *  5: .rela.text (SHT_RELA, 2 entries: PLT32 + GOTPCREL against host_helper)
 *  6: .symtab   (SHT_SYMTAB, 3 entries: UNDEF, entry_fn, host_helper)
 *  7: .strtab   (SHT_STRTAB)
 *  8: .shstrtab (SHT_STRTAB)
 */
static void build_base_elf(test_elf_buf_t *b, int with_relocs) {
    buf_init(b);
    keel_hp_elf64_ehdr_t eh;
    memset(&eh, 0, sizeof(eh));
    eh.e_ident[0] = 0x7f;
    eh.e_ident[1] = 'E';
    eh.e_ident[2] = 'L';
    eh.e_ident[3] = 'F';
    eh.e_ident[4] = 2; /* ELFCLASS64 */
    eh.e_ident[5] = 1; /* ELFDATA2LSB */
    eh.e_ident[6] = 1; /* EV_CURRENT */
    eh.e_type = 1;     /* ET_REL */
    eh.e_machine = 62; /* EM_X86_64 */
    eh.e_version = 1;
    eh.e_ehsize = sizeof(keel_hp_elf64_ehdr_t);
    eh.e_shentsize = sizeof(keel_hp_elf64_shdr_t);
    eh.e_shnum = 9;
    eh.e_shstrndx = 8;
    buf_append(b, &eh, sizeof(eh));

    /* 1: .text (call rel32; mov rax, [rip+disp32]; ret) */
    buf_align(b, 16);
    uint8_t text_code[16] = {
        0xE8, 0x00, 0x00, 0x00, 0x00, /* call host_helper (r_offset = 1) */
        0x48, 0x8B, 0x05, 0x00, 0x00, 0x00, 0x00, /* mov rax, [rip + got] (r_offset = 8) */
        0xC3, 0x90, 0x90, 0x90
    };
    size_t text_off = buf_append(b, text_code, sizeof(text_code));

    /* 2: .rodata */
    buf_align(b, 8);
    uint64_t ro_val = 0x1122334455667788ULL;
    size_t ro_off = buf_append(b, &ro_val, sizeof(ro_val));

    /* 3: .data */
    uint32_t data_val = 0xCAFEBABEu;
    size_t data_off = buf_append(b, &data_val, sizeof(data_val));

    /* 5: .rela.text */
    buf_align(b, 8);
    keel_hp_elf64_rela_t relas[2];
    memset(relas, 0, sizeof(relas));
    /* sym 2 = host_helper, type 4 = R_X86_64_PLT32 */
    relas[0].r_offset = 1;
    relas[0].r_info = ((uint64_t)2u << 32) | 4u;
    relas[0].r_addend = -4;
    /* sym 2 = host_helper, type 9 = R_X86_64_GOTPCREL */
    relas[1].r_offset = 8;
    relas[1].r_info = ((uint64_t)2u << 32) | 9u;
    relas[1].r_addend = -4;
    size_t rela_off = with_relocs ? buf_append(b, relas, sizeof(relas)) : b->len;
    size_t rela_sz = with_relocs ? sizeof(relas) : 0;

    /* 7: .strtab */
    static const char strtab_bytes[] = "\0entry_fn\0host_helper\0";
    size_t strtab_off = buf_append(b, strtab_bytes, sizeof(strtab_bytes));

    /* 6: .symtab */
    buf_align(b, 8);
    keel_hp_elf64_sym_t syms[3];
    memset(syms, 0, sizeof(syms));
    /* sym 1: entry_fn in section 1 (.text) */
    syms[1].st_name = 1;
    syms[1].st_info = (1u << 4) | 2u; /* STB_GLOBAL | STT_FUNC */
    syms[1].st_shndx = 1;
    syms[1].st_value = 0;
    syms[1].st_size = sizeof(text_code);
    /* sym 2: host_helper (SHN_UNDEF) */
    syms[2].st_name = 10;
    syms[2].st_info = (1u << 4) | 2u;
    syms[2].st_shndx = 0;
    size_t symtab_off = buf_append(b, syms, sizeof(syms));

    /* 8: .shstrtab */
    static const char shstr_bytes[] =
        "\0.text\0.rodata\0.data\0.bss\0.rela.text\0.symtab\0.strtab\0.shstrtab\0";
    size_t shstr_off = buf_append(b, shstr_bytes, sizeof(shstr_bytes));

    /* Section headers */
    buf_align(b, 8);
    size_t shoff = b->len;
    keel_hp_elf64_shdr_t shdrs[9];
    memset(shdrs, 0, sizeof(shdrs));

    /* 1: .text */
    shdrs[1].sh_name = 1;
    shdrs[1].sh_type = 1; /* SHT_PROGBITS */
    shdrs[1].sh_flags = 0x6u; /* SHF_ALLOC | SHF_EXECINSTR */
    shdrs[1].sh_offset = text_off;
    shdrs[1].sh_size = sizeof(text_code);
    shdrs[1].sh_addralign = 16;

    /* 2: .rodata */
    shdrs[2].sh_name = 7;
    shdrs[2].sh_type = 1;
    shdrs[2].sh_flags = 0x2u; /* SHF_ALLOC */
    shdrs[2].sh_offset = ro_off;
    shdrs[2].sh_size = sizeof(ro_val);
    shdrs[2].sh_addralign = 8;

    /* 3: .data */
    shdrs[3].sh_name = 15;
    shdrs[3].sh_type = 1;
    shdrs[3].sh_flags = 0x3u; /* SHF_ALLOC | SHF_WRITE */
    shdrs[3].sh_offset = data_off;
    shdrs[3].sh_size = sizeof(data_val);
    shdrs[3].sh_addralign = 1;

    /* 4: .bss (SHT_NOBITS, larger than file, sh_addralign == 0) */
    shdrs[4].sh_name = 21;
    shdrs[4].sh_type = 8; /* SHT_NOBITS */
    shdrs[4].sh_flags = 0x3u; /* SHF_ALLOC | SHF_WRITE */
    shdrs[4].sh_offset = data_off + sizeof(data_val);
    shdrs[4].sh_size = 8192;
    shdrs[4].sh_addralign = 0;

    /* 5: .rela.text */
    shdrs[5].sh_name = 26;
    shdrs[5].sh_type = 4; /* SHT_RELA */
    shdrs[5].sh_offset = rela_off;
    shdrs[5].sh_size = rela_sz;
    shdrs[5].sh_link = 6;
    shdrs[5].sh_info = 1;
    shdrs[5].sh_addralign = 8;
    shdrs[5].sh_entsize = sizeof(keel_hp_elf64_rela_t);

    /* 6: .symtab */
    shdrs[6].sh_name = 37;
    shdrs[6].sh_type = 2; /* SHT_SYMTAB */
    shdrs[6].sh_offset = symtab_off;
    shdrs[6].sh_size = sizeof(syms);
    shdrs[6].sh_link = 7;
    shdrs[6].sh_info = 1;
    shdrs[6].sh_addralign = 8;
    shdrs[6].sh_entsize = sizeof(keel_hp_elf64_sym_t);

    /* 7: .strtab */
    shdrs[7].sh_name = 45;
    shdrs[7].sh_type = 3; /* SHT_STRTAB */
    shdrs[7].sh_offset = strtab_off;
    shdrs[7].sh_size = sizeof(strtab_bytes);
    shdrs[7].sh_addralign = 1;

    /* 8: .shstrtab */
    shdrs[8].sh_name = 53;
    shdrs[8].sh_type = 3; /* SHT_STRTAB */
    shdrs[8].sh_offset = shstr_off;
    shdrs[8].sh_size = sizeof(shstr_bytes);
    shdrs[8].sh_addralign = 1;

    buf_append(b, shdrs, sizeof(shdrs));
    eh.e_shoff = shoff;
    memcpy(b->data, &eh, sizeof(eh));
}

static keel_hp_elf64_shdr_t *elf_shdr_mut(test_elf_buf_t *b, uint32_t idx) {
    keel_hp_elf64_ehdr_t eh;
    memcpy(&eh, b->data, sizeof(eh));
    return (keel_hp_elf64_shdr_t *)(b->data + (size_t)eh.e_shoff + (size_t)idx * sizeof(keel_hp_elf64_shdr_t));
}

static void test_checked_helpers(void) {
    uint64_t out = 0;

    assert(keel_hp_add_u64(10u, 20u, &out) && out == 30u);
    assert(keel_hp_add_u64(UINT64_MAX, 0u, &out) && out == UINT64_MAX);
    assert(!keel_hp_add_u64(UINT64_MAX, 1u, &out));
    assert(!keel_hp_add_u64(UINT64_MAX - 5u, 6u, &out));

    assert(keel_hp_mul_u64(0u, UINT64_MAX, &out) && out == 0u);
    assert(keel_hp_mul_u64(UINT64_MAX, 0u, &out) && out == 0u);
    assert(keel_hp_mul_u64(16u, 4u, &out) && out == 64u);
    assert(!keel_hp_mul_u64(UINT64_MAX, 2u, &out));
    assert(!keel_hp_mul_u64((1ULL << 60), 16u, &out));

    assert(keel_hp_range_in_bounds(0u, 0u, 0u));
    assert(keel_hp_range_in_bounds(64u, 0u, 64u));
    assert(!keel_hp_range_in_bounds(65u, 0u, 64u));
    assert(keel_hp_range_in_bounds(32u, 32u, 64u));
    assert(!keel_hp_range_in_bounds(32u, 33u, 64u));
    assert(!keel_hp_range_in_bounds(UINT64_MAX - 8u, 16u, 64u));
    assert(!keel_hp_range_in_bounds(16u, UINT64_MAX, 64u));

    assert(keel_hp_is_valid_align(0u));
    assert(keel_hp_is_valid_align(1u));
    assert(keel_hp_is_valid_align(2u));
    assert(keel_hp_is_valid_align(4096u));
    assert(keel_hp_is_valid_align(1ULL << 63));
    assert(!keel_hp_is_valid_align(3u));
    assert(!keel_hp_is_valid_align(6u));
    assert(!keel_hp_is_valid_align(4095u));
    assert(!keel_hp_is_valid_align(UINT64_MAX));

    assert(keel_hp_align_up_checked(7u, 0u, &out) && out == 7u);
    assert(keel_hp_align_up_checked(7u, 1u, &out) && out == 7u);
    assert(keel_hp_align_up_checked(UINT64_MAX, 0u, &out) && out == UINT64_MAX);
    assert(keel_hp_align_up_checked(UINT64_MAX, 1u, &out) && out == UINT64_MAX);
    assert(keel_hp_align_up_checked(1u, 16u, &out) && out == 16u);
    assert(keel_hp_align_up_checked(16u, 16u, &out) && out == 16u);
    assert(!keel_hp_align_up_checked(1u, 3u, &out));
    assert(!keel_hp_align_up_checked((1ULL << 63) + 1u, 1ULL << 63, &out));
    assert(!keel_hp_align_up_checked(UINT64_MAX, 4096u, &out));
    assert(!keel_hp_align_up_checked(UINT64_MAX - 4094u, 4096u, &out));
}

static void test_valid_elf_and_zero_length_sections(const char *obj_path) {
    /* 1. Valid ELF with > 2 GiB PLT jump island + GOT + SHT_NOBITS (.bss) */
    test_elf_buf_t elf;
    build_base_elf(&elf, 1);
    write_file(obj_path, elf.data, elf.len);
    buf_free(&elf);

    mock_server_t srv;
    /* remote_base = 0x100000000, export_addr = 0x300000000 (> 2 GiB apart) */
    mock_server_start(&srv, 0x100000000ULL, 0x300000000ULL, 3u);

    uint64_t entry = 0, epoch = 0;
    char err[256];
    int32_t rc = keel_hp_relocate_object_uds(
        obj_path, srv.sock_path, "entry_fn", 0, 0, &entry, &epoch, err, sizeof(err));
    if (rc != 0) {
        fprintf(stderr, "valid ELF failed (%d): %s\n", rc, err);
    }
    assert(rc == 0);
    assert(entry == 0x100000000ULL);
    assert(epoch == 42u);
    mock_server_finish(&srv);

    /* 2. Valid ELF with zero-length allocatable sections at EOF and empty RELA */
    build_base_elf(&elf, 0);
    keel_hp_elf64_shdr_t *ro = elf_shdr_mut(&elf, 2);
    ro->sh_offset = elf.len;
    ro->sh_size = 0;
    ro->sh_addralign = 0;
    keel_hp_elf64_shdr_t *rw = elf_shdr_mut(&elf, 3);
    rw->sh_offset = elf.len;
    rw->sh_size = 0;
    rw->sh_addralign = 1;
    keel_hp_elf64_shdr_t *bss = elf_shdr_mut(&elf, 4);
    bss->sh_size = 0;
    bss->sh_addralign = 0;
    keel_hp_elf64_shdr_t *rela = elf_shdr_mut(&elf, 5);
    rela->sh_offset = elf.len;
    rela->sh_size = 0;
    rela->sh_entsize = 0;
    write_file(obj_path, elf.data, elf.len);
    buf_free(&elf);

    mock_server_start(&srv, 0x200000000ULL, 0x200010000ULL, 3u);
    entry = 0;
    epoch = 0;
    rc = keel_hp_relocate_object_uds(
        obj_path, srv.sock_path, "entry_fn", 0, 0, &entry, &epoch, err, sizeof(err));
    if (rc != 0) {
        fprintf(stderr, "zero-length section ELF failed (%d): %s\n", rc, err);
    }
    assert(rc == 0);
    assert(entry == 0x200000000ULL);
    assert(epoch == 42u);
    mock_server_finish(&srv);
}

static void assert_reject(const char *obj_path, const test_elf_buf_t *elf, int32_t expected_rc, const char *label) {
    write_file(obj_path, elf->data, elf->len);
    uint64_t entry = 123, epoch = 456;
    char err[256];
    int32_t rc = keel_hp_relocate_object_uds(
        obj_path, "/tmp/kova_r12_nonexistent.sock", "entry_fn", 0, 0, &entry, &epoch, err, sizeof(err));
    if (rc != expected_rc) {
        fprintf(stderr, "case '%s' expected rc=%d, got rc=%d (err=%s)\n", label, expected_rc, rc, err);
    }
    assert(rc == expected_rc);
    assert(entry == 0);
    assert(epoch == 0);
}

static void test_malformed_bounds_and_layout(const char *obj_path) {
    test_elf_buf_t elf;

    /* 1. Section header table offset wrap-around */
    build_base_elf(&elf, 1);
    {
        keel_hp_elf64_ehdr_t eh;
        memcpy(&eh, elf.data, sizeof(eh));
        eh.e_shoff = UINT64_MAX - 16u;
        memcpy(elf.data, &eh, sizeof(eh));
    }
    assert_reject(obj_path, &elf, 3, "shdr table wrap-around");
    buf_free(&elf);

    /* 2. Section header table truncated by 1 byte */
    build_base_elf(&elf, 1);
    elf.len -= 1;
    assert_reject(obj_path, &elf, 3, "shdr table truncated");
    buf_free(&elf);

    /* 3. shstrtab offset wrap-around */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 8)->sh_offset = UINT64_MAX - 8u;
    elf_shdr_mut(&elf, 8)->sh_size = 16u;
    assert_reject(obj_path, &elf, 6, "shstrtab wrap-around");
    buf_free(&elf);

    /* 4. symtab offset wrap-around */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 6)->sh_offset = UINT64_MAX - 8u;
    elf_shdr_mut(&elf, 6)->sh_size = sizeof(keel_hp_elf64_sym_t);
    assert_reject(obj_path, &elf, 6, "symtab wrap-around");
    buf_free(&elf);

    /* 5. strtab out of bounds */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 7)->sh_offset = elf.len;
    elf_shdr_mut(&elf, 7)->sh_size = 1u;
    assert_reject(obj_path, &elf, 6, "strtab out of bounds");
    buf_free(&elf);

    /* 6. Allocatable section wrap-around */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 1)->sh_offset = UINT64_MAX - 8u;
    elf_shdr_mut(&elf, 1)->sh_size = 16u;
    assert_reject(obj_path, &elf, 6, "alloc section wrap-around");
    buf_free(&elf);

    /* 7. Zero-length allocatable section with offset past EOF */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 2)->sh_offset = elf.len + 1u;
    elf_shdr_mut(&elf, 2)->sh_size = 0u;
    assert_reject(obj_path, &elf, 6, "zero-length section past EOF");
    buf_free(&elf);

    /* 8. RELA section wrap-around */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 5)->sh_offset = UINT64_MAX - 8u;
    elf_shdr_mut(&elf, 5)->sh_size = sizeof(keel_hp_elf64_rela_t);
    assert_reject(obj_path, &elf, 6, "RELA wrap-around");
    buf_free(&elf);

    /* 9. RELA section with invalid entsize */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 5)->sh_entsize = 0u;
    assert_reject(obj_path, &elf, 6, "RELA bad entsize");
    buf_free(&elf);

    /* 10. Non-power-of-two alignment (3) */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 1)->sh_addralign = 3u;
    assert_reject(obj_path, &elf, 6, "non-pow2 align 3");
    buf_free(&elf);

    /* 11. Non-power-of-two alignment (6) */
    build_base_elf(&elf, 1);
    elf_shdr_mut(&elf, 2)->sh_addralign = 6u;
    assert_reject(obj_path, &elf, 6, "non-pow2 align 6");
    buf_free(&elf);

    /* 12. Alignment result overflow (align_up wraps uint64_t) */
    build_base_elf(&elf, 0);
    elf_shdr_mut(&elf, 3)->sh_addralign = 1ULL << 63;
    elf_shdr_mut(&elf, 4)->sh_addralign = 1ULL << 63;
    assert_reject(obj_path, &elf, 6, "align_up overflow");
    buf_free(&elf);

    /* 13. Section layout addition overflow via SHT_NOBITS */
    build_base_elf(&elf, 0);
    elf_shdr_mut(&elf, 4)->sh_size = UINT64_MAX - 8u;
    assert_reject(obj_path, &elf, 6, "SHT_NOBITS layout add overflow");
    buf_free(&elf);

    /* 14. Segment page alignment overflow via SHT_NOBITS */
    build_base_elf(&elf, 0);
    elf_shdr_mut(&elf, 3)->sh_size = 0u;
    elf_shdr_mut(&elf, 4)->sh_size = UINT64_MAX - 8192u - 4094u;
    assert_reject(obj_path, &elf, 6, "segment page align overflow");
    buf_free(&elf);

    /* 15. Slab layout exceeds protocol capacity (KEEL_HP_BYTE_LIMIT) */
    build_base_elf(&elf, 0);
    elf_shdr_mut(&elf, 4)->sh_size = (uint64_t)KEEL_HP_BYTE_LIMIT + 4096u;
    assert_reject(obj_path, &elf, 6, "slab exceeds protocol capacity");
    buf_free(&elf);

    /* 16. Huge power-of-two alignment exceeds protocol capacity */
    build_base_elf(&elf, 0);
    elf_shdr_mut(&elf, 4)->sh_addralign = (uint64_t)KEEL_HP_BYTE_LIMIT * 2u;
    assert_reject(obj_path, &elf, 6, "huge alignment exceeds capacity");
    buf_free(&elf);
}

int main(void) {
    char obj_path[128];
    snprintf(obj_path, sizeof(obj_path), "/tmp/kova_r12_elf_bounds_%d.o", (int)getpid());

    test_checked_helpers();
    test_valid_elf_and_zero_length_sections(obj_path);
    test_malformed_bounds_and_layout(obj_path);

    unlink(obj_path);
    printf("PASS test_rt_hotpatch_elf_bounds\n");
    return 0;
}
