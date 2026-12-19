#ifndef KEEL_HOTPATCH_RELOC_CORE_H
#define KEEL_HOTPATCH_RELOC_CORE_H

/*
 * Self-contained ELF64 x86_64 out-of-process UDS object relocator (KOV-370).
 * Shared by keel_llvm_bridge_jitlink_hotpatch fallback and keel_rt_hotpatch_object_uds.
 *
 * Implements KLHP v1 QUERY_SYMBOLS -> RESERVE_SLAB -> section layout ->
 * relocation with > 2 GiB 64-bit PLT jump-island & GOT synthesis -> COMMIT_SLAB.
 */

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(_WIN32)
#include <errno.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#endif

#ifndef KEEL_HP_MAGIC
#define KEEL_HP_MAGIC 0x50484C4Bu
#define KEEL_HP_OP_QUERY_SYMBOLS 1
#define KEEL_HP_OP_RESERVE_SLAB  2
#define KEEL_HP_OP_COMMIT_SLAB   3
#define KEEL_HP_PROT_RO 1
#define KEEL_HP_PROT_RW 2
#define KEEL_HP_PROT_RX 3
#endif

#ifndef KEEL_HP_BYTE_LIMIT
#define KEEL_HP_BYTE_LIMIT (64u << 20)
#endif

static void keel_hp_set_err(char *buf, size_t cap, const char *msg) {
    if (buf && cap) snprintf(buf, cap, "%s", msg ? msg : "");
}

#if defined(_WIN32)

static int32_t keel_hp_relocate_object_uds(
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
    (void)object_path;
    (void)uds_socket_path;
    (void)entry_symbol;
    (void)slot_index;
    (void)addr_hint;
    if (out_entry_addr) *out_entry_addr = 0;
    if (out_epoch) *out_epoch = 0;
    keel_hp_set_err(err_buf, err_cap, "AF_UNIX hotpatch is unsupported on Windows");
    return 9;
}

#else /* POSIX */

typedef struct keel_hp_elf64_ehdr {
    unsigned char e_ident[16];
    uint16_t e_type;
    uint16_t e_machine;
    uint32_t e_version;
    uint64_t e_entry;
    uint64_t e_phoff;
    uint64_t e_shoff;
    uint32_t e_flags;
    uint16_t e_ehsize;
    uint16_t e_phentsize;
    uint16_t e_phnum;
    uint16_t e_shentsize;
    uint16_t e_shnum;
    uint16_t e_shstrndx;
} keel_hp_elf64_ehdr_t;

typedef struct keel_hp_elf64_shdr {
    uint32_t sh_name;
    uint32_t sh_type;
    uint64_t sh_flags;
    uint64_t sh_addr;
    uint64_t sh_offset;
    uint64_t sh_size;
    uint32_t sh_link;
    uint32_t sh_info;
    uint64_t sh_addralign;
    uint64_t sh_entsize;
} keel_hp_elf64_shdr_t;

typedef struct keel_hp_elf64_sym {
    uint32_t st_name;
    unsigned char st_info;
    unsigned char st_other;
    uint16_t st_shndx;
    uint64_t st_value;
    uint64_t st_size;
} keel_hp_elf64_sym_t;

typedef struct keel_hp_elf64_rela {
    uint64_t r_offset;
    uint64_t r_info;
    int64_t r_addend;
} keel_hp_elf64_rela_t;

typedef struct keel_hp_wire_hdr {
    uint32_t magic;
    uint16_t opcode;
    uint16_t reserved;
    uint32_t payload_len;
} keel_hp_wire_hdr_t;

typedef struct keel_hp_wire_seg {
    uint64_t page_offset;
    uint64_t page_bytes;
    uint32_t prot_kind;
    uint32_t pad;
} keel_hp_wire_seg_t;

typedef struct keel_hp_commit_meta {
    uint32_t slab_id;
    uint32_t slot_index;
    uint64_t entry_addr;
    uint64_t eh_frame_addr;
    uint64_t eh_frame_size;
    uint32_t num_segs;
    uint32_t pad;
} keel_hp_commit_meta_t;

typedef struct keel_hp_wire_export {
    char name[64];
    uint64_t addr;
} keel_hp_wire_export_t;

typedef struct keel_hp_sec_map {
    uint32_t sh_idx;
    uint32_t prot_kind;
    uint64_t slab_offset;
    uint64_t size;
    int is_eh_frame;
} keel_hp_sec_map_t;

typedef struct keel_hp_stub_slot {
    uint32_t sym_idx;
    uint64_t stub_target;
    uint64_t stub_offset;
    uint64_t got_offset;
    int has_stub;
    int has_got;
} keel_hp_stub_slot_t;

static int keel_hp_send_all(int fd, const void *buf, size_t len) {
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

static int keel_hp_recv_all(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, p + got, len - got, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            return -1;
        }
        got += (size_t)n;
    }
    return 0;
}

static int keel_hp_add_u64(uint64_t a, uint64_t b, uint64_t *out) {
    if (b > UINT64_MAX - a) return 0;
    *out = a + b;
    return 1;
}

static int keel_hp_mul_u64(uint64_t a, uint64_t b, uint64_t *out) {
    if (a != 0u && b > UINT64_MAX / a) return 0;
    *out = a * b;
    return 1;
}

static int keel_hp_range_in_bounds(uint64_t offset, uint64_t size, uint64_t limit) {
    return offset <= limit && size <= (limit - offset);
}

static int keel_hp_is_valid_align(uint64_t align) {
    return align == 0u || (align & (align - 1u)) == 0u;
}

static int keel_hp_align_up_checked(uint64_t v, uint64_t a, uint64_t *out) {
    uint64_t mask;
    uint64_t sum;
    if (a == 0u || a == 1u) {
        *out = v;
        return 1;
    }
    if (!keel_hp_is_valid_align(a)) return 0;
    mask = a - 1u;
    if (!keel_hp_add_u64(v, mask, &sum)) return 0;
    *out = sum & ~mask;
    return 1;
}

static const char *keel_hp_cstr_at(const char *tab, size_t tab_len, uint32_t off) {
    if (!tab || off >= tab_len) return "";
    if (!memchr(tab + off, '\0', tab_len - off)) return "";
    return tab + off;
}

static void keel_hp_read_shdr(
    const uint8_t *obj,
    uint64_t shoff,
    uint32_t idx,
    keel_hp_elf64_shdr_t *out)
{
    memcpy(out, obj + (size_t)shoff + (size_t)idx * sizeof(*out), sizeof(*out));
}

static void keel_hp_read_sym(
    const uint8_t *obj,
    uint64_t symoff,
    uint32_t idx,
    keel_hp_elf64_sym_t *out)
{
    memcpy(out, obj + (size_t)symoff + (size_t)idx * sizeof(*out), sizeof(*out));
}

static void keel_hp_read_rela(
    const uint8_t *obj,
    uint64_t relaoff,
    size_t idx,
    keel_hp_elf64_rela_t *out)
{
    memcpy(out, obj + (size_t)relaoff + idx * sizeof(*out), sizeof(*out));
}

static int keel_hp_fits_i32(int64_t delta) {
    return delta >= -2147483648LL && delta <= 2147483647LL;
}

static uint64_t keel_hp_lookup_export(
    const keel_hp_wire_export_t *exports,
    uint32_t count,
    const char *name)
{
    uint32_t i;
    if (!name || !name[0]) return 0;
    for (i = 0; i < count; ++i) {
        if (strncmp(exports[i].name, name, 64) == 0) return exports[i].addr;
        if (name[0] == '_' && strncmp(exports[i].name, name + 1, 64) == 0) return exports[i].addr;
    }
    return 0;
}

static int32_t keel_hp_resolve_reloc_symbol(
    const keel_hp_elf64_sym_t *sym,
    uint16_t e_shnum,
    const int32_t *sh_to_map,
    const keel_hp_sec_map_t *sec_maps,
    uint64_t remote_base,
    const char *strtab,
    size_t strtab_len,
    const keel_hp_wire_export_t *exports,
    uint32_t exp_count,
    uint64_t *out_sym_addr,
    char *err_buf,
    size_t err_cap)
{
    if (sym->st_shndx == 0 /* SHN_UNDEF */) {
        const char *nm = keel_hp_cstr_at(strtab, strtab_len, sym->st_name);
        uint64_t addr = keel_hp_lookup_export(exports, exp_count, nm);
        if (addr == 0) {
            char msg[256];
            snprintf(msg, sizeof(msg), "unresolved target symbol: %s", nm);
            keel_hp_set_err(err_buf, err_cap, msg);
            return 7;
        }
        *out_sym_addr = addr;
        return 0;
    }
    if (sym->st_shndx == 0xFFF1u /* SHN_ABS */) {
        *out_sym_addr = sym->st_value;
        return 0;
    }
    if (sym->st_shndx < e_shnum && sh_to_map[sym->st_shndx] >= 0) {
        *out_sym_addr = remote_base +
                        sec_maps[sh_to_map[sym->st_shndx]].slab_offset +
                        sym->st_value;
        return 0;
    }
    keel_hp_set_err(err_buf, err_cap, "relocation references unmapped section");
    return 7;
}

static uint64_t keel_hp_reloc_value_target(uint64_t sym_addr, int64_t addend) {
    return sym_addr + (uint64_t)addend;
}

/*
 * Logical execution target for an x86-64 4-byte PC-relative branch relocation
 * (R_X86_64_PC32 / R_X86_64_PLT32). At patch site P, RIP after the 4-byte
 * displacement is P + 4, so direct encoding (S + A - P) lands at S + A + 4.
 */
static uint64_t keel_hp_branch_logical_target(uint64_t sym_addr, int64_t addend) {
    return sym_addr + (uint64_t)addend + 4u;
}

/*
 * Encode a 4-byte PC-relative displacement at patch_addr (next RIP = patch_addr + 4)
 * that transfers control directly to target_addr.
 */
static int64_t keel_hp_encode_rel32_to_target(uint64_t target_addr, uint64_t patch_addr) {
    return (int64_t)(target_addr - (patch_addr + 4u));
}

static int32_t keel_hp_get_or_emit_jump_island(
    keel_hp_stub_slot_t *stubs,
    size_t *num_stubs,
    uint64_t max_relocs,
    uint8_t *slab_buf,
    uint64_t *next_stub_off,
    uint32_t sym_i,
    uint64_t logical_target,
    uint64_t *out_stub_off,
    char *err_buf,
    size_t err_cap)
{
    size_t si_k;
    for (si_k = 0; si_k < *num_stubs; ++si_k) {
        if (stubs[si_k].has_stub &&
            stubs[si_k].stub_target == logical_target) {
            *out_stub_off = stubs[si_k].stub_offset;
            return 0;
        }
    }
    if ((uint64_t)(*num_stubs) >= max_relocs) {
        keel_hp_set_err(err_buf, err_cap, "jump island table exhausted");
        return 6;
    }
    {
        /* Synthesize 64-bit jump island: jmp qword ptr [rip + 0]; .quad logical_target */
        uint64_t stub_off = *next_stub_off;
        uint8_t *sp = slab_buf + (size_t)stub_off;
        *next_stub_off += 16u;
        sp[0] = 0xFF;
        sp[1] = 0x25;
        sp[2] = 0x00;
        sp[3] = 0x00;
        sp[4] = 0x00;
        sp[5] = 0x00;
        memcpy(sp + 6, &logical_target, 8);
        sp[14] = 0x90;
        sp[15] = 0x90;
        stubs[*num_stubs].sym_idx = sym_i;
        stubs[*num_stubs].stub_target = logical_target;
        stubs[*num_stubs].stub_offset = stub_off;
        stubs[*num_stubs].has_stub = 1;
        (*num_stubs)++;
        *out_stub_off = stub_off;
    }
    return 0;
}

static int32_t keel_hp_relocate_object_uds(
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
    FILE *fp = NULL;
    uint8_t *obj = NULL;
    size_t obj_len = 0;
    int fd = -1;
    keel_hp_wire_export_t *exports = NULL;
    keel_hp_sec_map_t *sec_maps = NULL;
    int32_t *sh_to_map = NULL;
    keel_hp_stub_slot_t *stubs = NULL;
    uint8_t *slab_buf = NULL;
    int32_t rc = 7;

    if (out_entry_addr) *out_entry_addr = 0;
    if (out_epoch) *out_epoch = 0;
    keel_hp_set_err(err_buf, err_cap, NULL);

    if (!object_path || !object_path[0] || !uds_socket_path || !uds_socket_path[0] ||
        !entry_symbol || !entry_symbol[0]) {
        keel_hp_set_err(err_buf, err_cap, "invalid hotpatch argument");
        return 1;
    }

    fp = fopen(object_path, "rb");
    if (!fp) {
        keel_hp_set_err(err_buf, err_cap, "cannot open hotpatch object file");
        return 5;
    }
    if (fseek(fp, 0, SEEK_END) != 0) {
        fclose(fp);
        keel_hp_set_err(err_buf, err_cap, "cannot seek hotpatch object file");
        return 5;
    }
    {
        long fsz = ftell(fp);
        if (fsz < (long)sizeof(keel_hp_elf64_ehdr_t) || fsz > (long)KEEL_HP_BYTE_LIMIT) {
            fclose(fp);
            keel_hp_set_err(err_buf, err_cap, "invalid hotpatch object size");
            return 5;
        }
        obj_len = (size_t)fsz;
    }
    rewind(fp);
    obj = (uint8_t *)malloc(obj_len);
    if (!obj || fread(obj, 1, obj_len, fp) != obj_len) {
        fclose(fp);
        free(obj);
        keel_hp_set_err(err_buf, err_cap, "cannot read hotpatch object file");
        return 5;
    }
    fclose(fp);
    fp = NULL;

    {
        keel_hp_elf64_ehdr_t eh;
        uint64_t shdr_table_bytes = 0;
        memcpy(&eh, obj, sizeof(eh));
        if (eh.e_ident[0] != 0x7f || eh.e_ident[1] != 'E' ||
            eh.e_ident[2] != 'L' || eh.e_ident[3] != 'F' ||
            eh.e_ident[4] != 2 || eh.e_ident[5] != 1 ||
            eh.e_type != 1 /* ET_REL */ || eh.e_machine != 62 /* EM_X86_64 */ ||
            eh.e_shentsize != sizeof(keel_hp_elf64_shdr_t) ||
            eh.e_shnum == 0 ||
            !keel_hp_mul_u64((uint64_t)eh.e_shnum, (uint64_t)sizeof(keel_hp_elf64_shdr_t), &shdr_table_bytes) ||
            !keel_hp_range_in_bounds(eh.e_shoff, shdr_table_bytes, (uint64_t)obj_len)) {
            keel_hp_set_err(err_buf, err_cap, "unsupported object format (expected ELF64 x86_64 ET_REL)");
            rc = 3;
            goto cleanup;
        }

        const char *shstr = "";
        size_t shstr_len = 0;
        if (eh.e_shstrndx < eh.e_shnum) {
            keel_hp_elf64_shdr_t ss;
            keel_hp_read_shdr(obj, eh.e_shoff, eh.e_shstrndx, &ss);
            if (!keel_hp_range_in_bounds(ss.sh_offset, ss.sh_size, (uint64_t)obj_len)) {
                keel_hp_set_err(err_buf, err_cap, "corrupt ELF64 shstrtab");
                rc = 6;
                goto cleanup;
            }
            if (ss.sh_size > 0u) {
                shstr = (const char *)(obj + (size_t)ss.sh_offset);
                shstr_len = (size_t)ss.sh_size;
            }
        }

        /* Locate SYMTAB and validate/count all RELA sections to upper-bound jump islands & GOT. */
        uint32_t symtab_idx = 0xFFFFFFFFu;
        uint64_t max_relocs = 0u;
        uint32_t si;
        for (si = 0; si < eh.e_shnum; ++si) {
            keel_hp_elf64_shdr_t sh;
            keel_hp_read_shdr(obj, eh.e_shoff, si, &sh);
            if (sh.sh_type == 2 /* SHT_SYMTAB */) symtab_idx = si;
            if (sh.sh_type == 4 /* SHT_RELA */) {
                if (!keel_hp_range_in_bounds(sh.sh_offset, sh.sh_size, (uint64_t)obj_len)) {
                    keel_hp_set_err(err_buf, err_cap, "RELA section out of bounds");
                    rc = 6;
                    goto cleanup;
                }
                if (sh.sh_size > 0u) {
                    uint64_t nrela;
                    if (sh.sh_entsize != sizeof(keel_hp_elf64_rela_t)) {
                        keel_hp_set_err(err_buf, err_cap, "corrupt ELF64 RELA section");
                        rc = 6;
                        goto cleanup;
                    }
                    nrela = sh.sh_size / (uint64_t)sizeof(keel_hp_elf64_rela_t);
                    if (!keel_hp_add_u64(max_relocs, nrela, &max_relocs)) {
                        keel_hp_set_err(err_buf, err_cap, "ELF64 relocation count overflow");
                        rc = 6;
                        goto cleanup;
                    }
                }
            }
        }
        if (symtab_idx == 0xFFFFFFFFu) {
            keel_hp_set_err(err_buf, err_cap, "ELF64 object missing SHT_SYMTAB");
            rc = 6;
            goto cleanup;
        }

        keel_hp_elf64_shdr_t sym_sh;
        keel_hp_read_shdr(obj, eh.e_shoff, symtab_idx, &sym_sh);
        if (sym_sh.sh_link >= eh.e_shnum) {
            keel_hp_set_err(err_buf, err_cap, "ELF64 object missing SHT_SYMTAB");
            rc = 6;
            goto cleanup;
        }
        keel_hp_elf64_shdr_t str_sh;
        keel_hp_read_shdr(obj, eh.e_shoff, sym_sh.sh_link, &str_sh);
        if (!keel_hp_range_in_bounds(sym_sh.sh_offset, sym_sh.sh_size, (uint64_t)obj_len) ||
            !keel_hp_range_in_bounds(str_sh.sh_offset, str_sh.sh_size, (uint64_t)obj_len) ||
            sym_sh.sh_entsize != sizeof(keel_hp_elf64_sym_t)) {
            keel_hp_set_err(err_buf, err_cap, "corrupt ELF64 symtab/strtab");
            rc = 6;
            goto cleanup;
        }
        uint32_t num_syms = (uint32_t)(sym_sh.sh_size / sizeof(keel_hp_elf64_sym_t));
        const char *strtab = (str_sh.sh_size > 0u) ? (const char *)(obj + (size_t)str_sh.sh_offset) : "";
        size_t strtab_len = (size_t)str_sh.sh_size;

        sec_maps = (keel_hp_sec_map_t *)calloc(eh.e_shnum, sizeof(keel_hp_sec_map_t));
        sh_to_map = (int32_t *)malloc((size_t)eh.e_shnum * sizeof(int32_t));
        if (!sec_maps || !sh_to_map) {
            keel_hp_set_err(err_buf, err_cap, "out of memory");
            rc = 8;
            goto cleanup;
        }
        for (si = 0; si < eh.e_shnum; ++si) sh_to_map[si] = -1;

        /* Group SHF_ALLOC sections into page-aligned RX, RO, RW segments. */
        const uint64_t page_sz = 4096u;
        uint32_t num_mapped = 0;
        uint64_t cur_off = 0;
        keel_hp_wire_seg_t segs[3];
        uint32_t num_segs = 0;
        uint64_t rx_stubs_off = 0;
        uint64_t ro_got_off = 0;
        uint32_t pass_prots[3];
        uint32_t pi;
        pass_prots[0] = KEEL_HP_PROT_RX;
        pass_prots[1] = KEEL_HP_PROT_RO;
        pass_prots[2] = KEEL_HP_PROT_RW;

        for (pi = 0; pi < 3; ++pi) {
            uint32_t want = pass_prots[pi];
            uint64_t seg_start = cur_off;
            int has_any = (want == KEEL_HP_PROT_RX && max_relocs > 0u) ||
                          (want == KEEL_HP_PROT_RO && max_relocs > 0u);
            for (si = 1; si < eh.e_shnum; ++si) {
                keel_hp_elf64_shdr_t sh;
                keel_hp_read_shdr(obj, eh.e_shoff, si, &sh);
                if ((sh.sh_flags & 0x2u /* SHF_ALLOC */) == 0u) continue;
                uint32_t pk = (sh.sh_flags & 0x4u /* SHF_EXECINSTR */) ? KEEL_HP_PROT_RX
                            : (sh.sh_flags & 0x1u /* SHF_WRITE */) ? KEEL_HP_PROT_RW
                            : KEEL_HP_PROT_RO;
                if (pk != want) continue;
                if (sh.sh_type != 8 /* SHT_NOBITS */ &&
                    !keel_hp_range_in_bounds(sh.sh_offset, sh.sh_size, (uint64_t)obj_len)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 section out of bounds");
                    rc = 6;
                    goto cleanup;
                }
                if (!keel_hp_align_up_checked(cur_off, sh.sh_addralign, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "invalid ELF64 section alignment");
                    rc = 6;
                    goto cleanup;
                }
                const char *sname = keel_hp_cstr_at(shstr, shstr_len, sh.sh_name);
                sec_maps[num_mapped].sh_idx = si;
                sec_maps[num_mapped].prot_kind = pk;
                sec_maps[num_mapped].slab_offset = cur_off;
                sec_maps[num_mapped].size = sh.sh_size;
                sec_maps[num_mapped].is_eh_frame = (strcmp(sname, ".eh_frame") == 0) ? 1 : 0;
                sh_to_map[si] = (int32_t)num_mapped;
                num_mapped++;
                if (!keel_hp_add_u64(cur_off, sh.sh_size, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 section layout overflow");
                    rc = 6;
                    goto cleanup;
                }
                has_any = 1;
            }
            if (want == KEEL_HP_PROT_RX && max_relocs > 0u) {
                uint64_t stub_bytes = 0u;
                if (!keel_hp_align_up_checked(cur_off, 16u, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 jump island layout overflow");
                    rc = 6;
                    goto cleanup;
                }
                rx_stubs_off = cur_off;
                /* 16 bytes per jump island: FF 25 00 00 00 00 <u64 target> + 2-byte pad */
                if (!keel_hp_mul_u64(max_relocs, 16u, &stub_bytes) ||
                    !keel_hp_add_u64(cur_off, stub_bytes, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 jump island layout overflow");
                    rc = 6;
                    goto cleanup;
                }
            }
            if (want == KEEL_HP_PROT_RO && max_relocs > 0u) {
                uint64_t got_bytes = 0u;
                if (!keel_hp_align_up_checked(cur_off, 8u, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 GOT layout overflow");
                    rc = 6;
                    goto cleanup;
                }
                ro_got_off = cur_off;
                if (!keel_hp_mul_u64(max_relocs, 8u, &got_bytes) ||
                    !keel_hp_add_u64(cur_off, got_bytes, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 GOT layout overflow");
                    rc = 6;
                    goto cleanup;
                }
            }
            if (has_any) {
                if (cur_off == seg_start) {
                    if (!keel_hp_add_u64(cur_off, 1u, &cur_off)) {
                        keel_hp_set_err(err_buf, err_cap, "ELF64 segment layout overflow");
                        rc = 6;
                        goto cleanup;
                    }
                }
                if (!keel_hp_align_up_checked(cur_off, page_sz, &cur_off)) {
                    keel_hp_set_err(err_buf, err_cap, "ELF64 segment page alignment overflow");
                    rc = 6;
                    goto cleanup;
                }
                segs[num_segs].page_offset = seg_start;
                segs[num_segs].page_bytes = cur_off - seg_start;
                segs[num_segs].prot_kind = want;
                segs[num_segs].pad = 0;
                num_segs++;
            }
        }
        if (num_segs == 0) {
            keel_hp_set_err(err_buf, err_cap, "ELF64 object has no allocatable sections");
            rc = 6;
            goto cleanup;
        }
        uint64_t total_slab_bytes = cur_off;
        uint64_t commit_payload_len = 0u;
        uint64_t seg_table_bytes = (uint64_t)num_segs * (uint64_t)sizeof(keel_hp_wire_seg_t);
        if (total_slab_bytes == 0u ||
            total_slab_bytes > (uint64_t)KEEL_HP_BYTE_LIMIT ||
            total_slab_bytes > (uint64_t)SIZE_MAX ||
            (max_relocs > 0u && max_relocs > (uint64_t)(SIZE_MAX / sizeof(keel_hp_stub_slot_t))) ||
            !keel_hp_add_u64((uint64_t)sizeof(keel_hp_commit_meta_t), seg_table_bytes, &commit_payload_len) ||
            !keel_hp_add_u64(commit_payload_len, total_slab_bytes, &commit_payload_len) ||
            commit_payload_len > (uint64_t)UINT32_MAX) {
            keel_hp_set_err(err_buf, err_cap, "ELF64 slab layout exceeds capacity");
            rc = 6;
            goto cleanup;
        }

        /* Connect to target AF_UNIX socket. */
        fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0) {
            keel_hp_set_err(err_buf, err_cap, "socket(AF_UNIX) failed");
            rc = 5;
            goto cleanup;
        }
        {
            struct sockaddr_un saddr;
            memset(&saddr, 0, sizeof(saddr));
            saddr.sun_family = AF_UNIX;
            if (strlen(uds_socket_path) >= sizeof(saddr.sun_path)) {
                keel_hp_set_err(err_buf, err_cap, "UDS socket path too long");
                rc = 1;
                goto cleanup;
            }
            memcpy(saddr.sun_path, uds_socket_path, strlen(uds_socket_path));
            if (connect(fd, (const struct sockaddr *)&saddr, sizeof(saddr)) != 0) {
                keel_hp_set_err(err_buf, err_cap, "cannot connect to UDS hotpatch listener");
                rc = 5;
                goto cleanup;
            }
        }

        /* Step 1: QUERY_SYMBOLS */
        {
            keel_hp_wire_hdr_t qhdr;
            uint32_t exp_count = 0;
            qhdr.magic = KEEL_HP_MAGIC;
            qhdr.opcode = KEEL_HP_OP_QUERY_SYMBOLS;
            qhdr.reserved = 0;
            qhdr.payload_len = 0;
            if (keel_hp_send_all(fd, &qhdr, sizeof(qhdr)) != 0 ||
                keel_hp_recv_all(fd, &exp_count, sizeof(exp_count)) != 0 ||
                exp_count > 4096u) {
                keel_hp_set_err(err_buf, err_cap, "KLHP QUERY_SYMBOLS handshake failed");
                rc = 5;
                goto cleanup;
            }
            if (exp_count > 0) {
                exports = (keel_hp_wire_export_t *)calloc(exp_count, sizeof(keel_hp_wire_export_t));
                if (!exports ||
                    keel_hp_recv_all(fd, exports, exp_count * sizeof(keel_hp_wire_export_t)) != 0) {
                    keel_hp_set_err(err_buf, err_cap, "KLHP QUERY_SYMBOLS payload read failed");
                    rc = 5;
                    goto cleanup;
                }
            }

            /* Step 2: RESERVE_SLAB */
            struct {
                uint64_t total_bytes;
                uint64_t page_size;
                uint64_t addr_hint;
            } rreq;
            struct {
                uint32_t status;
                uint32_t slab_id;
                uint64_t remote_base;
            } rresp;
            keel_hp_wire_hdr_t rhdr;
            rreq.total_bytes = total_slab_bytes;
            rreq.page_size = page_sz;
            rreq.addr_hint = addr_hint;
            rhdr.magic = KEEL_HP_MAGIC;
            rhdr.opcode = KEEL_HP_OP_RESERVE_SLAB;
            rhdr.reserved = 0;
            rhdr.payload_len = (uint32_t)sizeof(rreq);
            if (keel_hp_send_all(fd, &rhdr, sizeof(rhdr)) != 0 ||
                keel_hp_send_all(fd, &rreq, sizeof(rreq)) != 0 ||
                keel_hp_recv_all(fd, &rresp, sizeof(rresp)) != 0 ||
                rresp.status != 0 || rresp.remote_base == 0) {
                keel_hp_set_err(err_buf, err_cap, "KLHP RESERVE_SLAB rejected by target");
                rc = 7;
                goto cleanup;
            }

            /* Step 3: Populate local slab & apply x86_64 relocations against remote_base. */
            slab_buf = (uint8_t *)calloc(1, (size_t)total_slab_bytes);
            if (!slab_buf) {
                keel_hp_set_err(err_buf, err_cap, "out of memory allocating slab buffer");
                rc = 8;
                goto cleanup;
            }
            if (max_relocs > 0u) {
                stubs = (keel_hp_stub_slot_t *)calloc((size_t)max_relocs, sizeof(keel_hp_stub_slot_t));
                if (!stubs) {
                    keel_hp_set_err(err_buf, err_cap, "out of memory allocating stub table");
                    rc = 8;
                    goto cleanup;
                }
            }

            uint64_t eh_frame_addr = 0;
            uint64_t eh_frame_size = 0;
            uint32_t mi;
            for (mi = 0; mi < num_mapped; ++mi) {
                keel_hp_elf64_shdr_t sh;
                keel_hp_read_shdr(obj, eh.e_shoff, sec_maps[mi].sh_idx, &sh);
                if (sh.sh_type != 8 /* SHT_NOBITS */ && sh.sh_size > 0u) {
                    memcpy(slab_buf + (size_t)sec_maps[mi].slab_offset,
                           obj + (size_t)sh.sh_offset,
                           (size_t)sh.sh_size);
                }
                if (sec_maps[mi].is_eh_frame && sh.sh_size > 0u) {
                    eh_frame_addr = rresp.remote_base + sec_maps[mi].slab_offset;
                    eh_frame_size = sh.sh_size;
                }
            }

            size_t num_stubs = 0;
            uint64_t next_stub_off = rx_stubs_off;
            uint64_t next_got_off = ro_got_off;

            for (si = 1; si < eh.e_shnum; ++si) {
                keel_hp_elf64_shdr_t rsh;
                keel_hp_read_shdr(obj, eh.e_shoff, si, &rsh);
                if (rsh.sh_type != 4 /* SHT_RELA */) continue;
                if (rsh.sh_info >= eh.e_shnum || sh_to_map[rsh.sh_info] < 0) continue;
                if (!keel_hp_range_in_bounds(rsh.sh_offset, rsh.sh_size, (uint64_t)obj_len)) {
                    keel_hp_set_err(err_buf, err_cap, "RELA section out of bounds");
                    rc = 6;
                    goto cleanup;
                }
                if (rsh.sh_size == 0u) continue;
                if (rsh.sh_entsize != sizeof(keel_hp_elf64_rela_t)) {
                    keel_hp_set_err(err_buf, err_cap, "corrupt ELF64 RELA section");
                    rc = 6;
                    goto cleanup;
                }
                const keel_hp_sec_map_t *tmap = &sec_maps[sh_to_map[rsh.sh_info]];
                size_t nrela = (size_t)(rsh.sh_size / sizeof(keel_hp_elf64_rela_t));
                size_t ri;
                for (ri = 0; ri < nrela; ++ri) {
                    keel_hp_elf64_rela_t rel;
                    keel_hp_read_rela(obj, rsh.sh_offset, ri, &rel);
                    uint32_t sym_i = (uint32_t)(rel.r_info >> 32);
                    uint32_t rtype = (uint32_t)(rel.r_info & 0xFFFFFFFFu);
                    if (rtype == 0 /* R_X86_64_NONE */) continue;
                    if (sym_i >= num_syms || rel.r_offset >= tmap->size) {
                        keel_hp_set_err(err_buf, err_cap, "invalid relocation symbol/offset");
                        rc = 6;
                        goto cleanup;
                    }
                    keel_hp_elf64_sym_t sym;
                    keel_hp_read_sym(obj, sym_sh.sh_offset, sym_i, &sym);
                    uint64_t sym_addr = 0;
                    {
                        int32_t sym_rc = keel_hp_resolve_reloc_symbol(
                            &sym, eh.e_shnum, sh_to_map, sec_maps, rresp.remote_base,
                            strtab, strtab_len, exports, exp_count,
                            &sym_addr, err_buf, err_cap);
                        if (sym_rc != 0) {
                            rc = sym_rc;
                            goto cleanup;
                        }
                    }

                    uint64_t patch_off = tmap->slab_offset + rel.r_offset;
                    uint64_t P = rresp.remote_base + patch_off;
                    uint8_t *patch_ptr = slab_buf + (size_t)patch_off;

                    if (rtype == 1 /* R_X86_64_64 */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 8u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        uint64_t val = keel_hp_reloc_value_target(sym_addr, rel.r_addend);
                        memcpy(patch_ptr, &val, 8);
                    } else if (rtype == 2 /* R_X86_64_PC32 */ || rtype == 4 /* R_X86_64_PLT32 */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 4u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        uint64_t logical_target = keel_hp_branch_logical_target(sym_addr, rel.r_addend);
                        int64_t delta = keel_hp_encode_rel32_to_target(logical_target, P);
                        if (!keel_hp_fits_i32(delta)) {
                            uint64_t stub_off = 0;
                            int32_t stub_rc = keel_hp_get_or_emit_jump_island(
                                stubs, &num_stubs, max_relocs, slab_buf, &next_stub_off,
                                sym_i, logical_target, &stub_off, err_buf, err_cap);
                            if (stub_rc != 0) {
                                rc = stub_rc;
                                goto cleanup;
                            }
                            delta = keel_hp_encode_rel32_to_target(rresp.remote_base + stub_off, P);
                            if (!keel_hp_fits_i32(delta)) {
                                keel_hp_set_err(err_buf, err_cap, "jump island displacement out of i32 range");
                                rc = 7;
                                goto cleanup;
                            }
                        }
                        int32_t d32 = (int32_t)delta;
                        memcpy(patch_ptr, &d32, 4);
                    } else if (rtype == 9  /* R_X86_64_GOTPCREL */ ||
                               rtype == 41 /* R_X86_64_GOTPCRELX */ ||
                               rtype == 42 /* R_X86_64_REX_GOTPCRELX */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 4u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        size_t si_k;
                        uint64_t got_off = 0;
                        int found_got = 0;
                        for (si_k = 0; si_k < num_stubs; ++si_k) {
                            if (stubs[si_k].has_got && stubs[si_k].sym_idx == sym_i) {
                                got_off = stubs[si_k].got_offset;
                                found_got = 1;
                                break;
                            }
                        }
                        if (!found_got) {
                            if ((uint64_t)num_stubs >= max_relocs) {
                                keel_hp_set_err(err_buf, err_cap, "GOT table exhausted");
                                rc = 6;
                                goto cleanup;
                            }
                            got_off = next_got_off;
                            next_got_off += 8u;
                            memcpy(slab_buf + (size_t)got_off, &sym_addr, 8);
                            stubs[num_stubs].sym_idx = sym_i;
                            stubs[num_stubs].got_offset = got_off;
                            stubs[num_stubs].has_got = 1;
                            num_stubs++;
                        }
                        int64_t delta = (int64_t)(((rresp.remote_base + got_off) + (uint64_t)rel.r_addend) - P);
                        if (!keel_hp_fits_i32(delta)) {
                            keel_hp_set_err(err_buf, err_cap, "GOT slot displacement out of i32 range");
                            rc = 7;
                            goto cleanup;
                        }
                        int32_t d32 = (int32_t)delta;
                        memcpy(patch_ptr, &d32, 4);
                    } else if (rtype == 10 /* R_X86_64_32 */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 4u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        uint64_t val = keel_hp_reloc_value_target(sym_addr, rel.r_addend);
                        if (val > 0xFFFFFFFFULL) {
                            keel_hp_set_err(err_buf, err_cap, "R_X86_64_32 overflow");
                            rc = 7;
                            goto cleanup;
                        }
                        uint32_t v32 = (uint32_t)val;
                        memcpy(patch_ptr, &v32, 4);
                    } else if (rtype == 11 /* R_X86_64_32S */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 4u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        int64_t val = (int64_t)keel_hp_reloc_value_target(sym_addr, rel.r_addend);
                        if (!keel_hp_fits_i32(val)) {
                            keel_hp_set_err(err_buf, err_cap, "R_X86_64_32S overflow");
                            rc = 7;
                            goto cleanup;
                        }
                        int32_t v32 = (int32_t)val;
                        memcpy(patch_ptr, &v32, 4);
                    } else if (rtype == 24 /* R_X86_64_PC64 */) {
                        if (!keel_hp_range_in_bounds(rel.r_offset, 8u, tmap->size)) {
                            keel_hp_set_err(err_buf, err_cap, "relocation write out of section bounds");
                            rc = 6;
                            goto cleanup;
                        }
                        int64_t val = (int64_t)(keel_hp_reloc_value_target(sym_addr, rel.r_addend) - P);
                        memcpy(patch_ptr, &val, 8);
                    } else {
                        keel_hp_set_err(err_buf, err_cap, "unsupported x86_64 relocation kind");
                        rc = 7;
                        goto cleanup;
                    }
                }
            }

            /* Resolve entry symbol address in remote slab. */
            uint64_t entry_addr = 0;
            uint32_t syi;
            for (syi = 1; syi < num_syms; ++syi) {
                keel_hp_elf64_sym_t sym;
                keel_hp_read_sym(obj, sym_sh.sh_offset, syi, &sym);
                if (sym.st_shndx == 0 || sym.st_shndx >= eh.e_shnum) continue;
                if (sh_to_map[sym.st_shndx] < 0) continue;
                const char *nm = keel_hp_cstr_at(strtab, strtab_len, sym.st_name);
                if (strcmp(nm, entry_symbol) == 0 ||
                    (nm[0] == '_' && strcmp(nm + 1, entry_symbol) == 0)) {
                    entry_addr = rresp.remote_base +
                                 sec_maps[sh_to_map[sym.st_shndx]].slab_offset +
                                 sym.st_value;
                    break;
                }
            }
            if (entry_addr == 0) {
                char msg[256];
                snprintf(msg, sizeof(msg), "entry symbol not found in patch object: %s", entry_symbol);
                keel_hp_set_err(err_buf, err_cap, msg);
                rc = 7;
                goto cleanup;
            }

            /* Step 4: COMMIT_SLAB */
            keel_hp_commit_meta_t cmeta;
            struct {
                uint32_t status;
                uint32_t pad;
                uint64_t active_epoch;
            } cack;
            keel_hp_wire_hdr_t chdr;
            cmeta.slab_id = rresp.slab_id;
            cmeta.slot_index = slot_index;
            cmeta.entry_addr = entry_addr;
            cmeta.eh_frame_addr = eh_frame_addr;
            cmeta.eh_frame_size = eh_frame_size;
            cmeta.num_segs = num_segs;
            cmeta.pad = 0;

            chdr.magic = KEEL_HP_MAGIC;
            chdr.opcode = KEEL_HP_OP_COMMIT_SLAB;
            chdr.reserved = 0;
            chdr.payload_len = (uint32_t)commit_payload_len;

            if (keel_hp_send_all(fd, &chdr, sizeof(chdr)) != 0 ||
                keel_hp_send_all(fd, &cmeta, sizeof(cmeta)) != 0 ||
                keel_hp_send_all(fd, segs, num_segs * sizeof(keel_hp_wire_seg_t)) != 0 ||
                keel_hp_send_all(fd, slab_buf, (size_t)total_slab_bytes) != 0 ||
                keel_hp_recv_all(fd, &cack, sizeof(cack)) != 0 ||
                cack.status != 0) {
                keel_hp_set_err(err_buf, err_cap, "KLHP COMMIT_SLAB failed");
                rc = 7;
                goto cleanup;
            }

            if (out_entry_addr) *out_entry_addr = entry_addr;
            if (out_epoch) *out_epoch = cack.active_epoch;
            rc = 0;
        }
    }

cleanup:
    if (fd >= 0) close(fd);
    free(slab_buf);
    free(stubs);
    free(sh_to_map);
    free(sec_maps);
    free(exports);
    free(obj);
    return rc;
}

#endif /* _WIN32 */

#endif /* KEEL_HOTPATCH_RELOC_CORE_H */
