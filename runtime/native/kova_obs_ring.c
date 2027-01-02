#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#elif defined(__linux__)
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#elif !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#endif
#include <kova/runtime/kova_obs.h>
#include <kova/runtime/kova_obs_safepoint.h>
#include "rt_atomic.h"
#include "kova_obs_internal.h"
static bool live(void);
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#include <sddl.h>
#else
#include <errno.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#endif

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KOBS requires little-endian stores"
#endif

typedef struct {
    char path[4096];
    kova_obs_ring_header_t *hdr;
} kova_obs_mapping_t;
static uint32_t kova_obs_epoch = 1;
static uint64_t kova_obs_incarnation;
static kova_obs_ring_header_t kova_obs_template;
static uintptr_t kova_obs_image_base, kova_obs_exec_start, kova_obs_exec_end;

static void kova_obs_text(uintptr_t base, uintptr_t start, uintptr_t size) {
    if (start < base || !size || size > UINTPTR_MAX - start)
        return;
    kova_obs_image_base = base;
    kova_obs_exec_start = start;
    kova_obs_exec_end = start + size;
    kova_obs_template.text_rva = start - base;
}

#if defined(__APPLE__)
#include <mach-o/dyld.h>
#if defined(__arm64e__)
#include <ptrauth.h>
#endif

static void kova_obs_image(void) {
    const struct mach_header_64 *mh = (const void *)_dyld_get_image_header(0);
    if (!mh || mh->magic != MH_MAGIC_64)
        return;
    const uint8_t *p = (const void *)(mh + 1);
    size_t left = mh->sizeofcmds;
    for (uint32_t i = 0; i < mh->ncmds && left >= sizeof(struct load_command); ++i) {
        const struct load_command *cmd = (const void *)p;
        if (cmd->cmdsize < sizeof(*cmd) || cmd->cmdsize > left)
            return;
        if (cmd->cmd == LC_UUID && cmd->cmdsize >= sizeof(struct uuid_command)) {
            const struct uuid_command *u = (const void *)p;
            memcpy(kova_obs_template.build_id, u->uuid, sizeof(u->uuid));
            kova_obs_template.build_id_len = sizeof(u->uuid);
            kova_obs_template.build_id_kind = KOVA_OBS_BUILD_ID_MACHO;
        } else if (cmd->cmd == LC_SEGMENT_64 && cmd->cmdsize >= sizeof(struct segment_command_64)) {
            const struct segment_command_64 *seg = (const void *)p;
            if (!strncmp(seg->segname, SEG_TEXT, sizeof(seg->segname)) && (seg->initprot & VM_PROT_EXECUTE)) {
                uintptr_t base = seg->vmaddr + _dyld_get_image_vmaddr_slide(0);
                kova_obs_text(base, base, seg->vmsize);
            }
        }
        left -= cmd->cmdsize;
        p += cmd->cmdsize;
    }
}
#elif defined(__linux__)
#include <link.h>
#include <sys/auxv.h>

extern const unsigned char __ehdr_start[];

static void kova_obs_notes(const uint8_t *p, size_t left) {
    while (left >= sizeof(ElfW(Nhdr))) {
        ElfW(Nhdr) note;
        memcpy(&note, p, sizeof(note));
        left -= sizeof(note);
        p += sizeof(note);
        uint64_t names = ((uint64_t)note.n_namesz + 3) & ~UINT64_C(3);
        uint64_t desc = ((uint64_t)note.n_descsz + 3) & ~UINT64_C(3);
        if (names + desc > left)
            return;
        if (note.n_type == NT_GNU_BUILD_ID && note.n_namesz == 4 && !memcmp(p, "GNU", 4) && note.n_descsz) {
            size_t n = note.n_descsz > 32 ? 32 : note.n_descsz;
            memcpy(kova_obs_template.build_id, p + names, n);
            kova_obs_template.build_id_len = (uint8_t)n;
            kova_obs_template.build_id_kind = KOVA_OBS_BUILD_ID_ELF;
            return;
        }
        p += names + desc;
        left -= names + desc;
    }
}

static int kova_obs_main_phdr(struct dl_phdr_info *info, size_t size, void *data) {
    (void)size;
    (void)data;
    if (info->dlpi_name && *info->dlpi_name)
        return 0;
    uintptr_t base = UINTPTR_MAX;
    const ElfW(Phdr) *text = NULL;
    for (unsigned i = 0; i < info->dlpi_phnum; ++i) {
        const ElfW(Phdr) *load = &info->dlpi_phdr[i];
        if (load->p_type != PT_LOAD)
            continue;
        if (load->p_vaddr < base)
            base = load->p_vaddr;
        if ((load->p_flags & PF_X) && !text)
            text = load;
        // Only read notes backed by a readable mapping in the main image.
        if (!(load->p_flags & PF_R) || kova_obs_template.build_id_len)
            continue;
        for (unsigned j = 0; j < info->dlpi_phnum; ++j) {
            const ElfW(Phdr) *note = &info->dlpi_phdr[j];
            if (note->p_type == PT_NOTE && note->p_vaddr >= load->p_vaddr &&
                note->p_filesz <= load->p_memsz &&
                note->p_vaddr - load->p_vaddr <= load->p_memsz - note->p_filesz)
                kova_obs_notes((const void *)(info->dlpi_addr + note->p_vaddr), note->p_filesz);
        }
    }
    if (text)
        kova_obs_text(info->dlpi_addr + base, info->dlpi_addr + text->p_vaddr, text->p_memsz);
    return 1;
}

static void kova_obs_image(void) {
    if (dl_iterate_phdr(kova_obs_main_phdr, NULL) && kova_obs_exec_end > kova_obs_exec_start)
        return;
    // Static musl (and musl reporting a nonempty main dlpi_name) falls back to auxv.
    const uintptr_t phdr_addr = (uintptr_t)getauxval(AT_PHDR);
    const unsigned long phnum = getauxval(AT_PHNUM);
    if (!phdr_addr || !phnum || getauxval(AT_PHENT) != sizeof(ElfW(Phdr)))
        return;
    if (phnum > (UINTPTR_MAX - phdr_addr) / sizeof(ElfW(Phdr)) || phnum > UINT16_MAX)
        return;
    const ElfW(Phdr) *phdr = (const ElfW(Phdr) *)phdr_addr;
    uintptr_t load_bias = 0;
    bool have_bias = false;
    for (unsigned long i = 0; i < phnum; ++i) {
        if (phdr[i].p_type == PT_PHDR && phdr[i].p_vaddr <= phdr_addr) {
            load_bias = phdr_addr - phdr[i].p_vaddr;
            have_bias = true;
            break;
        }
    }
    if (!have_bias) {
        const ElfW(Ehdr) *ehdr = (const ElfW(Ehdr) *)(const void *)__ehdr_start;
        const uint64_t phdr_bytes = (uint64_t)phnum * sizeof(ElfW(Phdr));
        for (unsigned long i = 0; i < phnum; ++i) {
            if (phdr[i].p_type != PT_LOAD || ehdr->e_phoff < phdr[i].p_offset)
                continue;
            const uint64_t rel = (uint64_t)(ehdr->e_phoff - phdr[i].p_offset);
            if (rel > (uint64_t)phdr[i].p_filesz || phdr_bytes > (uint64_t)phdr[i].p_filesz - rel)
                continue;
            if (rel > (uint64_t)UINTPTR_MAX - (uint64_t)phdr[i].p_vaddr)
                continue;
            const uintptr_t phdr_vaddr = (uintptr_t)((uint64_t)phdr[i].p_vaddr + rel);
            if (phdr_vaddr <= phdr_addr) {
                load_bias = phdr_addr - phdr_vaddr;
                have_bias = true;
                break;
            }
        }
    }
    if (!have_bias)
        return;
    struct dl_phdr_info info = {
        .dlpi_addr = load_bias,
        .dlpi_name = "",
        .dlpi_phdr = phdr,
        .dlpi_phnum = (ElfW(Half))phnum,
    };
    (void)kova_obs_main_phdr(&info, sizeof(info), NULL);
}
#elif defined(_WIN32)
static void kova_obs_image(void) {
    const uint8_t *base = (const void *)GetModuleHandleA(NULL);
    const IMAGE_DOS_HEADER *dos = (const void *)base;
    if (!base || dos->e_magic != IMAGE_DOS_SIGNATURE || dos->e_lfanew <= 0)
        return;
    const IMAGE_NT_HEADERS *nt = (const void *)(base + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE || nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR_MAGIC)
        return;
    DWORD size = nt->OptionalHeader.SizeOfImage;
    const IMAGE_SECTION_HEADER *sec = IMAGE_FIRST_SECTION(nt);
    for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i, ++sec) {
        if (!memcmp(sec->Name, ".text", 6) && (sec->Characteristics & IMAGE_SCN_MEM_EXECUTE) &&
            sec->VirtualAddress < size && sec->Misc.VirtualSize <= size - sec->VirtualAddress)
            kova_obs_text((uintptr_t)base, (uintptr_t)base + sec->VirtualAddress, sec->Misc.VirtualSize);
    }
    if (nt->OptionalHeader.NumberOfRvaAndSizes <= IMAGE_DIRECTORY_ENTRY_DEBUG)
        return;
    IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_DEBUG];
    if (!dir.VirtualAddress || dir.VirtualAddress >= size || dir.Size > size - dir.VirtualAddress)
        return;
    const IMAGE_DEBUG_DIRECTORY *debug = (const void *)(base + dir.VirtualAddress);
    for (size_t i = 0; i < dir.Size / sizeof(*debug); ++i) {
        DWORD rva = debug[i].AddressOfRawData;
        if (debug[i].Type != IMAGE_DEBUG_TYPE_CODEVIEW || !rva || rva >= size ||
            debug[i].SizeOfData < 24 || debug[i].SizeOfData > size - rva || memcmp(base + rva, "RSDS", 4))
            continue;
        // Canonical GUID field order followed by the original little-endian Age.
        static const uint8_t order[] = {3, 2, 1, 0, 5, 4, 7, 6, 8, 9, 10, 11, 12, 13, 14, 15};
        for (unsigned j = 0; j < 16; ++j)
            kova_obs_template.build_id[j] = base[rva + 4 + order[j]];
        memcpy(kova_obs_template.build_id + 16, base + rva + 20, 4);
        kova_obs_template.build_id_len = 20;
        kova_obs_template.build_id_kind = KOVA_OBS_BUILD_ID_PE_RSDS;
        return;
    }
}
#else
static void kova_obs_image(void) {}
#endif

uint32_t kova_obs_pc_to_loc_rva(uintptr_t pc) {
#if defined(__arm64e__)
    pc = (uintptr_t)ptrauth_strip((void *)pc, ptrauth_key_function_pointer);
#endif
    if (pc < kova_obs_exec_start || pc >= kova_obs_exec_end || pc - kova_obs_image_base >= KOVA_OBS_LOC_RVA_TAG)
        return 0;
    return KOVA_OBS_LOC_RVA_TAG | (uint32_t)(pc - kova_obs_image_base);
}

// Only instrumented callers reference this archive member. Keep the return
// address in the producer and resolve it against the immutable image bounds.
#if defined(_MSC_VER)
#include <intrin.h>
__declspec(noinline)
#else
__attribute__((noinline))
#endif
uint32_t kova_obs_caller_rva(void) {
#if defined(_MSC_VER)
    return kova_obs_pc_to_loc_rva((uintptr_t)_ReturnAddress());
#else
    return kova_obs_pc_to_loc_rva((uintptr_t)__builtin_extract_return_addr(__builtin_return_address(0)));
#endif
}

static size_t kova_obs_bytes(uint32_t capacity) {
    return sizeof(kova_obs_ring_header_t) + capacity * sizeof(kova_obs_record_t);
}

#ifdef __linux__
typedef enum {
    KOVA_OBS_RESERVE_OK = 0,
    KOVA_OBS_RESERVE_NO_SPACE,
    KOVA_OBS_RESERVE_UNSUPPORTED,
    KOVA_OBS_RESERVE_IO_ERROR,
} kova_obs_reserve_status_t;

static kova_obs_reserve_status_t kova_obs_classify_reserve_errno(int err) {
    switch (err) {
    case ENOSPC:
    case EDQUOT:
    case EFBIG:
    case ENOMEM:
        return KOVA_OBS_RESERVE_NO_SPACE;
    case EOPNOTSUPP:
#if defined(ENOTSUP) && ENOTSUP != EOPNOTSUPP
    case ENOTSUP:
#endif
    case ENOSYS:
        return KOVA_OBS_RESERVE_UNSUPPORTED;
    default:
        return KOVA_OBS_RESERVE_IO_ERROR;
    }
}

static kova_obs_reserve_status_t kova_obs_zero_fill_linux(int fd, size_t bytes) {
    static const uint8_t zeros[4096];
    size_t offset = 0;
    while (offset < bytes) {
        size_t chunk = bytes - offset;
        if (chunk > sizeof(zeros))
            chunk = sizeof(zeros);
        ssize_t written;
        do {
            written = pwrite(fd, zeros, chunk, (off_t)offset);
        } while (written < 0 && errno == EINTR);
        if (written < 0)
            return kova_obs_classify_reserve_errno(errno);
        if (written == 0)
            return KOVA_OBS_RESERVE_IO_ERROR;
        offset += (size_t)written;
    }
    return KOVA_OBS_RESERVE_OK;
}

static kova_obs_reserve_status_t kova_obs_reserve_linux(int fd, size_t bytes) {
    if (!bytes || (off_t)bytes <= 0 || (size_t)(off_t)bytes != bytes)
        return KOVA_OBS_RESERVE_IO_ERROR;
    int rc;
    do {
        rc = fallocate(fd, 0, 0, (off_t)bytes);
    } while (rc < 0 && errno == EINTR);
    if (rc == 0)
        return KOVA_OBS_RESERVE_OK;
    kova_obs_reserve_status_t status = kova_obs_classify_reserve_errno(errno);
    if (status == KOVA_OBS_RESERVE_UNSUPPORTED)
        return kova_obs_zero_fill_linux(fd, bytes);
    return status;
}
#endif

static bool kova_obs_map(kova_obs_mapping_t *m, uint32_t id, size_t bytes) {
    m->hdr = NULL;
    m->path[0] = '\0';
    const char *dir = getenv("KOVA_OBS_RING_DIR");
#ifdef _WIN32
    char tmp[MAX_PATH + 1];
    if (!dir || !*dir) {
        DWORD len = GetTempPathA(sizeof(tmp), tmp);
        if (!len || len >= sizeof(tmp))
            return false;
        dir = tmp;
    }
    unsigned long pid = GetCurrentProcessId();
#else
#ifdef __linux__
    if (!dir || !*dir)
        dir = "/dev/shm";
#else
    if (!dir || !*dir)
        dir = "/tmp";
#endif
    unsigned long pid = (unsigned long)getpid();
#endif
    int n = snprintf(m->path, sizeof(m->path), "%s/kova_obs_%lu_%llu_%u_%u.kobs", dir, pid,
                     (unsigned long long)kova_obs_incarnation, kova_obs_epoch, id);
    if (n < 0 || (size_t)n >= sizeof(m->path)) {
        m->path[0] = '\0';
        return false;
    }
#ifdef _WIN32
    PSECURITY_DESCRIPTOR sd;
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorA("D:P(A;;GA;;;OW)", SDDL_REVISION_1, &sd, NULL))
        return false;
    SECURITY_ATTRIBUTES sa = {sizeof(sa), sd, FALSE};
    HANDLE file = CreateFileA(m->path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ, &sa, CREATE_NEW,
                              FILE_ATTRIBUTE_NORMAL, NULL);
    LocalFree(sd);
    if (file == INVALID_HANDLE_VALUE)
        return false;
    HANDLE map = CreateFileMappingA(file, NULL, PAGE_READWRITE, (DWORD)((uint64_t)bytes >> 32), (DWORD)bytes, NULL);
    CloseHandle(file);
    if (map) {
        m->hdr = MapViewOfFile(map, FILE_MAP_WRITE, 0, 0, bytes);
        CloseHandle(map);
    }
    if (!m->hdr)
        DeleteFileA(m->path);
#else
    int fd = open(m->path, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        m->path[0] = '\0';
        return false;
    }
    bool reserved = false;
#ifdef __linux__
    reserved = kova_obs_reserve_linux(fd, bytes) == KOVA_OBS_RESERVE_OK;
#else
    reserved = ftruncate(fd, (off_t)bytes) == 0;
#endif
    if (reserved) {
        void *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (p != MAP_FAILED)
            m->hdr = p;
    }
    close(fd);
    if (!m->hdr) {
        unlink(m->path);
        m->path[0] = '\0';
    }
#endif
    return m->hdr != NULL;
}

// Keep the producer dependency in this optional archive member. The
// producer itself never references the ring or pulls its TLS into off builds.
extern void kova_obs_install_safepoint(uintptr_t, uint32_t);
extern void keel_mem_warn_arena_bloat(uintptr_t, int64_t, int64_t);

bool kova_obs_ring_binding_live(void) {
    return live();
}

static void forward_timed(uint64_t now, uintptr_t record, uintptr_t identity, uintptr_t extension) {
    if (!kova_obs_ring_binding_live()) {
        kova_obs_install_safepoint(0, 0);
        return;
    }
    kova_exec_safepoint_poll();
    kova_obs_emit_at(now, (const kova_obs_record_t *)record, (const obs_identity_v3_t *)identity,
                     (const obs_extension_v3_t *)extension);
}

static void kova_obs_forward(uintptr_t address) {
    if (!kova_obs_ring_binding_live()) {
        kova_obs_install_safepoint(0, 0);
        return;
    }
    kova_exec_safepoint_poll();
    kova_obs_record_t slot;
    memcpy(&slot, (const void *)address, sizeof(slot));
    // The always-linked arena runtime cannot depend on the optional recorder.
    // Resolve its retirement site here, only when forwarding to a live ring.
    if (slot.event_kind == KOVA_OBS_EV_ARENA_BLOAT_RETIRE && !slot.loc_id)
        slot.loc_id = kova_obs_pc_to_loc_rva((uintptr_t)keel_mem_warn_arena_bloat);
    // The C writer stamps publication time. Poll end carries elapsed ns.
    kova_obs_emit(slot.event_kind, slot.flags, slot.task_id, slot.loc_id, slot.arg0, slot.arg1);
}

// Seed runtimes see only the original first callback. Bit 31 advertises
// the second callback to v3 producers without a new seed link dependency.
typedef struct {
    void (*write)(uintptr_t);
    void (*write_at)(uint64_t, uintptr_t, uintptr_t, uintptr_t);
} obs_sink_table_t;
_Static_assert(offsetof(obs_sink_table_t, write_at) == sizeof(uintptr_t), "timed callback offset");
static const obs_sink_table_t kova_obs_sink = {kova_obs_forward, forward_timed};

kova_obs_pool_t obs;
static _Atomic uint64_t lifetime, cookies;
// Process-lifetime, demand-zero storage. A delayed writer can announce even
// after its original mapping is gone. Never zero a counter on pool reuse.
typedef struct { _Alignas(128) _Atomic uint32_t active; } writer_guard_t;
static writer_guard_t writer_guards[UINT16_MAX];
static _Alignas(128) _Atomic uint32_t control_active;

static bool online(void) { return (atomic_load(&lifetime) & 1) != 0; }
static _Thread_local struct {
    obs_writer_t *writer;
    writer_guard_t *guard;
    uint64_t lifetime, cookie;
    bool busy;
} local;
static kova_obs_mapping_t backing;
static char fatal_path[4112];
#ifdef _WIN32
static HANDLE fatal_file = INVALID_HANDLE_VALUE;
#else
static int fatal_file = -1;
#endif
static atomic_bool fatal_written;

// Control calls include unbound callers and transferable reader pins.
bool obs_enter(void) {
    atomic_fetch_add(&control_active, 1);
    if (online())
        return true;
    atomic_fetch_sub(&control_active, 1);
    return false;
}
void obs_leave(void) { atomic_fetch_sub(&control_active, 1); }

// SC orders the announcement and epoch check against close and drain.
// A late increment can miss the drain only if it also sees a changed epoch.
// Use a count so a reentrant call cannot drop the outer writer's pin.
static bool writer_enter(void) {
    atomic_fetch_add(&local.guard->active, 1);
    if (local.lifetime == atomic_load(&lifetime)) return true;
    atomic_fetch_sub(&local.guard->active, 1);
    return false;
}

static void writer_leave(void) { atomic_fetch_sub(&local.guard->active, 1); }

void obs_sleep(void) {
#ifdef _WIN32
    Sleep(1);
#else
    struct timespec t = {0, 1000000};
    nanosleep(&t, NULL);
#endif
}

static uint64_t option(const char *key, uint64_t value) {
    if (value) return value;
    const char *s = getenv(key);
    if (!s || !*s) return 0;
    char *end;
    unsigned long long n = strtoull(s, &end, 10);
    return *end || *s == '-' || !n ? 1 : n;
}

static bool negotiate(const kova_obs_config_v3_t *cfg) {
    uint32_t w = cfg->expected_producers;
    uint64_t slots = option("KOVA_OBS_RING_SLOTS", cfg->slots_per_segment);
    uint64_t depth = option("KOVA_OBS_SEGMENTS", cfg->segments_per_producer);
    uint64_t budget = option("KOVA_OBS_MAX_BYTES", cfg->mapping_budget_bytes);
    uint64_t aux = option("KOVA_OBS_AUX_BYTES", cfg->auxiliary_budget_bytes);
    if (!w || w > UINT16_MAX || cfg->max_readers > 64 ||
        (slots && (slots < 256 || slots > 16384)) ||
        (depth && (depth < 4 || depth > 16)) || (aux && aux < 16777216))
        return false;
    obs.expected = w;
    obs.readers = cfg->max_readers ? cfg->max_readers : 64;
    if (!budget || budget > SIZE_MAX) budget = SIZE_MAX;
    uint64_t limit = aux ? (aux - 16777216) / 131072 : w;
    for (uint32_t k = depth ? (uint32_t)depth : 6; k >= 4; --k) {
        for (uint32_t n = slots ? (uint32_t)slots : 1024; n >= 256; n /= 2) {
            size_t stride = (4096u + 176u * n + 65535u) & ~65535u;
            uint64_t fit = budget / (stride * k);
            if (fit > limit) fit = limit;
            if (fit > w) fit = w;
            if (fit > obs.workers) {
                obs.workers = (uint32_t)fit;
                obs.slots = n;
                obs.stride = stride;
                obs.depth = k;
                obs.bytes = stride * k * obs.workers;
            }
            if (fit == w) return true;
            if (slots) break;
        }
        if (depth) break;
    }
    return obs.workers && (cfg->flags & KOVA_OBS_BEST_EFFORT);
}

static void free_pool(void) {
    if (backing.hdr) {
#ifdef _WIN32
        UnmapViewOfFile(backing.hdr);
        DeleteFileA(backing.path);
#else
        munmap(backing.hdr, obs.bytes);
#endif
        backing.hdr = NULL;
    }
    free(obs.storage);
    obs = (kova_obs_pool_t){0};
}

static int init_pool(const kova_obs_config_v3_t *cfg, uint64_t incarnation, const uint8_t run[16], bool legacy) {
    if (online()) return KOVA_OBS_BUSY;
    if (!atomic_is_lock_free(&control_active) || !atomic_is_lock_free(&lifetime))
        return KOVA_OBS_UNSUPPORTED_ATOMICS;
    obs = (kova_obs_pool_t){0};
    if (!cfg || cfg->abi_size < sizeof(*cfg) || !negotiate(cfg)) return KOVA_OBS_NO_BUDGET;
    obs.legacy = legacy;
    obs.incarnation = kova_obs_incarnation = incarnation;
    size_t size = obs.workers * sizeof(obs_writer_t) + 127;
    obs.storage = calloc(1, size);
    if (!obs.storage || !kova_obs_map(&backing, 0, obs.bytes)) {
        free_pool();
        return KOVA_OBS_NO_BUDGET;
    }
#ifndef _WIN32
    unlink(backing.path);
#endif
    if (snprintf(obs.path, sizeof(obs.path), "%s.kbnd", backing.path) >= (int)sizeof(obs.path)) {
        free_pool();
        return KOVA_OBS_IO_ERROR;
    }
    obs.writers = (void *)(((uintptr_t)obs.storage + 127) & ~(uintptr_t)127);
    for (size_t i = 0; i < obs.bytes; i += 4096)
        ((volatile uint8_t *)backing.hdr)[i] = 0;
    kova_obs_template = (kova_obs_ring_header_t){
        .magic = KOVA_OBS_RING_MAGIC, .abi_major = 3, .header_bytes = 256,
        .registry_version = 3, .ticks_per_second = 1000000000,
        .origin_ticks = kova_obs_mono_ns(), .slot_count = obs.slots,
        .slot_bytes = 32, .clock_kind = KOVA_OBS_CLOCK_MONOTONIC_NS,
    };
    kova_obs_ring_header_t *h = &kova_obs_template;
    obs.history[0] = obs_calibrate();
    if (obs.history[0].anchor_mono_ns) {
        obs.samples = 1;
        obs.last_sample = h->origin_ticks = obs.history[0].anchor_mono_ns;
        h->origin_unix_ns = obs.history[0].anchor_unix_ns;
    }
#if defined(__aarch64__) || defined(_M_ARM64)
    h->machine = KOVA_OBS_MACHINE_AARCH64;
#elif defined(__x86_64__) || defined(_M_X64)
    h->machine = KOVA_OBS_MACHINE_X86_64;
#endif
    kova_obs_image();
    if (run)
        memcpy(h->run_id, run, sizeof(h->run_id));
    else {
        memcpy(h->run_id, &incarnation, 8);
        memcpy(h->run_id + 8, &h->origin_unix_ns, 8);
    }

    for (uint32_t i = 0; i < obs.workers; ++i) {
        obs_writer_t *w = obs.writers + i;
        w->header = *h;
        w->header.worker_id = i;
        w->ticks = h->origin_ticks;
        w->epoch_seq = UINT64_MAX;
        for (uint32_t j = 0; j < obs.depth; ++j) {
            uint8_t *p = (uint8_t *)backing.hdr + (i * obs.depth + j) * obs.stride;
            obs_segment_t *s = (void *)p;
            w->segments[j] = s;
            s->writer_index = i;
            s->records = (void *)(p + 4096);
            s->ids = (void *)(s->records + obs.slots);
            s->ext = (void *)(s->ids + obs.slots);
            atomic_init(&s->state, OBS_SEG_FREE);
        }
    }
    if (!obs_start()) { free_pool(); return KOVA_OBS_NO_BUDGET; }
    snprintf(fatal_path, sizeof(fatal_path), "%s.fatal", obs.path);
    atomic_store(&fatal_written, false);
#ifdef _WIN32
    fatal_file = CreateFileA(fatal_path, GENERIC_WRITE, FILE_SHARE_READ, NULL,
                             CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
#else
    fatal_file = open(fatal_path, O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC, 0600);
#endif
    atomic_fetch_add(&lifetime, 1);
    return KOVA_OBS_OK;
}

static void prepare(obs_writer_t *w, obs_segment_t *s) {
    uint64_t seq = w->header.next_seq;
    s->head = 0;
    s->frame = (kova_obs_header_v3_t){
        .base = w->header, .process_incarnation = obs.incarnation,
        .binding_gen = atomic_load(&w->generation), .segment_gen = ++w->segment_gen,
        .segment_begin_seq = seq, .retained = {seq, w->ticks, w->epoch_seq, w->ticks != 0, 0}
    };
    atomic_store_explicit(&s->state, OBS_SEG_ACTIVE, memory_order_relaxed);
}

static void seal(obs_writer_t *w, obs_segment_t *s, uint64_t epoch, bool final_cut) {
    s->final_cut = final_cut;
    s->frame.capture_epoch = epoch;
    s->frame.seal_mono_ns = kova_obs_mono_ns();
    s->frame.base.flags |= KOVA_OBS_FLAG_FROZEN;
    s->frame.identity_count = s->frame.extension_count = s->frame.record_count;
    s->admission_loss = w->lost;
    atomic_store_explicit(&s->state, OBS_SEG_SEALED, memory_order_release);
}

static bool rotate(obs_writer_t *w, uint64_t request) {
    bool cut = request != w->seen;
    uint32_t j = w->active;
    for (uint32_t n = 1; n < obs.depth; ++n) {
        if (++j == obs.depth) j = 0;
        obs_segment_t *next = w->segments[j];
        if (atomic_load_explicit(&next->state, memory_order_acquire) != OBS_SEG_FREE) continue;
        obs_segment_t *old = w->segments[w->active];
        prepare(w, next);
        w->active = j;
        w->seen = request;
        seal(w, old, cut ? request : 0, false);
        if (cut) atomic_store_explicit(&w->ack, request, memory_order_release);
        return true;
    }
    if (cut) {
        w->seen = request;
        atomic_store_explicit(&w->failed, request, memory_order_release);
    }
    return false;
}

void kova_obs_rotate_if_requested(void) {
    if (!local.guard || local.busy || !writer_enter()) return;
    local.busy = true;
    uint64_t request = atomic_load_explicit(&ctrl.request, memory_order_acquire);
    if (local.writer->seen != request) rotate(local.writer, request);
    local.busy = false;
    writer_leave();
}

static bool live(void) {
    return local.guard && local.lifetime == atomic_load(&lifetime);
}

void kova_obs_unbind_v3(void) {
    if (local.busy) return;
    if (obs_enter()) {
        if (live()) {
            obs_writer_t *w = local.writer;
            uint64_t request = atomic_load(&ctrl.request);
            bool cut = request != w->seen;
            seal(w, w->segments[w->active], cut ? request : 0, true);
            if (cut) atomic_store(&w->ack, request);
            w->seen = request;
            kova_obs_install_safepoint(0, 0);
            atomic_store(&w->owner, 0);
        }
        obs_leave();
    }
    local.guard = NULL;
    local.writer = NULL;
}

static int bind_index(uint32_t id, kova_obs_producer_key_t *out, bool indexed) {
    if (local.busy) return KOVA_OBS_BUSY;
    if (!obs_enter()) return KOVA_OBS_CLOSED;
    if (indexed && obs.legacy) {
        obs_leave();
        return KOVA_OBS_INCOMPATIBLE_POOL;
    }
    int rc = KOVA_OBS_NO_BUDGET;
    obs_writer_t *w = id < obs.workers ? obs.writers + id : NULL;
    if (!live() || w != local.writer || local.cookie != atomic_load(&w->owner)) {
        kova_obs_unbind_v3();
        if (!w) goto done;
        uint64_t zero = 0, cookie = atomic_fetch_add(&cookies, 1) + 1;
        if (!cookie || !atomic_compare_exchange_strong(&w->owner, &zero, cookie)) {
            rc = KOVA_OBS_DUPLICATE_WRITER;
            goto done;
        }
        uint32_t j = 0;
        while (j < obs.depth && atomic_load(&w->segments[j]->state) != OBS_SEG_FREE) ++j;
        if (j == obs.depth || atomic_load(&w->generation) == UINT32_MAX) {
            atomic_store(&w->owner, 0);
            rc = KOVA_OBS_NO_SPARE;
            goto done;
        }
        atomic_fetch_add(&w->generation, 1);
        w->active = j;
        w->seen = atomic_load(&ctrl.request);
        prepare(w, w->segments[j]);
        // Closing may have started while the control pin was held.
        local.lifetime = atomic_load(&lifetime);
        if (!(local.lifetime & 1)) {
            atomic_store(&w->owner, 0);
            rc = KOVA_OBS_CLOSED;
            goto done;
        }
        local.cookie = cookie;
        local.writer = w;
        local.guard = &writer_guards[id];
        kova_obs_install_safepoint((uintptr_t)&kova_obs_sink, UINT32_C(0x80000000));
    }
    if (out) *out = (kova_obs_producer_key_t){id, atomic_load(&w->generation), obs.incarnation};
    rc = KOVA_OBS_OK;
done:
    obs_leave();
    return rc;
}

int kova_obs_bind_v3(uint32_t id, kova_obs_producer_key_t *out) {
    return bind_index(id, out, true);
}

static void append(obs_writer_t *w, kova_obs_record_t r, const obs_identity_v3_t *id,
                   const obs_extension_v3_t *ext) {
    obs_segment_t *s = w->segments[w->active];
    kova_obs_header_v3_t *f = &s->frame;
    uint32_t i = s->head;
    if (f->record_count == obs.slots) {
        if (s->records[i].event_kind == KOVA_OBS_EV_TIME_EPOCH) {
            f->retained.epoch_ticks = s->records[i].arg0;
            f->retained.epoch_seq = f->retained.first_seq;
            f->retained.valid = f->retained.epoch_ticks != 0;
        }
        ++f->retained.first_seq;
        ++w->header.dropped_events;
    } else ++f->record_count;
    uint64_t gen = 1 + (w->header.next_seq - f->segment_begin_seq) / obs.slots;
    s->ids[i] = (obs_identity_v3_t){0};
    if ((id || r.task_id) && gen < (1u << 18)) {
        s->ids[i] = id ? *id : (obs_identity_v3_t){.task_id64=r.task_id};
        s->ids[i].token = r.task_id = ((uint32_t)gen << 14) | i;
    } else if (id || r.task_id) {
        r.task_id = 0;
        r.flags |= KOVA_OBS_IDENTITY_UNKNOWN;
    }
    s->ext[i] = ext ? *ext : (obs_extension_v3_t){0};
    if (ext) r.flags |= KOVA_OBS_EXTENSION;
    s->records[i] = r;
    if (++s->head == obs.slots) s->head = 0;
    f->base.next_seq = ++w->header.next_seq;
    f->base.dropped_events = w->header.dropped_events;
    atomic_store_explicit(&w->published, f->base.next_seq, memory_order_release);
}

static void emit_at(uint64_t now, kova_obs_record_t r, const obs_identity_v3_t *id,
                    const obs_extension_v3_t *ext, bool trusted) {
    if (!local.guard || !writer_enter()) return;
    obs_writer_t *w = local.writer;
    if (local.busy || (trusted && (!now || now < w->last))) {
        if (w->lost != UINT64_MAX) ++w->lost;
        goto done;
    }
    local.busy = true;
    uint64_t request = atomic_load_explicit(&ctrl.request, memory_order_acquire);
    if (request != w->seen || w->segments[w->active]->frame.record_count == obs.slots)
        rotate(w, request);
    bool regression = !now || now < w->last || now < w->ticks;
    if (regression || !w->ticks || now - w->ticks >= 0xf0000000u) {
        w->epoch_seq = w->header.next_seq;
        w->ticks = now;
        uint16_t flags = regression ? KOVA_OBS_DISCONTINUITY : 0;
        if (!now) flags |= KOVA_OBS_TIME_UNKNOWN;
        append(w, (kova_obs_record_t){.event_kind=KOVA_OBS_EV_TIME_EPOCH,
                                     .arg0=now, .flags=flags}, NULL, NULL);
        r.flags |= flags;
    }
    w->last = now;
    r.delta_ticks = (uint32_t)(now - w->ticks);
    append(w, r, id, ext);
    local.busy = false;
done:
    writer_leave();
}

void kova_obs_emit_at(uint64_t now, const kova_obs_record_t *r, const obs_identity_v3_t *id,
                      const obs_extension_v3_t *ext) {
    if (r) emit_at(now, *r, id, ext, true);
}

void kova_obs_emit(uint16_t kind, uint16_t flags, uint32_t task, uint32_t loc, uint64_t a0, uint64_t a1) {
    if (!local.guard) return;
    emit_at(kova_obs_mono_ns(), (kova_obs_record_t){0,kind,flags,task,loc,a0,a1}, NULL, NULL, false);
}

// The legacy API accepts sparse worker IDs. Assign each ID once, before
// publishing its first generation. V3 always indexes the immutable registry.
static atomic_flag lifecycle = ATOMIC_FLAG_INIT;
static char exit_path[4096];
static bool legacy_init(uint64_t incarnation, const uint8_t run[16]) {
    kova_obs_config_v3_t cfg = {.abi_size = sizeof(cfg), .expected_producers = 8};
    return init_pool(&cfg, incarnation, run, true) == KOVA_OBS_OK;
}

int kova_obs_init_v3(const kova_obs_config_v3_t *cfg, uint64_t incarnation, const uint8_t run[16]) {
    if (atomic_flag_test_and_set(&lifecycle)) return KOVA_OBS_BUSY;
    int rc = init_pool(cfg, incarnation, run, false);
    atomic_flag_clear(&lifecycle);
    return rc;
}

bool kova_obs_ring_init(uint64_t incarnation, const uint8_t run[16]) {
    if (atomic_flag_test_and_set(&lifecycle)) return false;
    bool ok = legacy_init(incarnation, run);
    atomic_flag_clear(&lifecycle);
    return ok;
}

static obs_writer_t *find_writer(uint32_t id) {
    for (uint32_t i = 0; i < obs.workers; ++i) {
        obs_writer_t *w = obs.writers + i;
        if (atomic_load(&w->generation) && w->header.worker_id == id) return w;
    }
    return NULL;
}

const kova_obs_ring_header_t *kova_obs_ring_acquire_worker(uint32_t id) {
    if (atomic_flag_test_and_set(&lifecycle)) {
        kova_obs_unbind_v3();
        return NULL;
    }
    const kova_obs_ring_header_t *h = NULL;
    if (online() || legacy_init(kova_obs_mono_ns(), NULL)) {
        obs_writer_t *w = find_writer(id);
        if (!w && obs.legacy) {
            for (uint32_t i = 0; i < obs.workers; ++i) {
                if (!atomic_load(&obs.writers[i].generation)) {
                    w = &obs.writers[i];
                    w->header.worker_id = id;
                    break;
                }
            }
        }
        uint32_t index = w ? (uint32_t)(w - obs.writers) : obs.legacy ? obs.workers : id;
        if (bind_index(index, NULL, false) == KOVA_OBS_OK) h = &local.writer->header;
    }
    atomic_flag_clear(&lifecycle);
    return h;
}

size_t kova_obs_ring_mapped_bytes(void) {
    if (!obs_enter()) return 0;
    size_t size = obs.bytes;
    obs_leave();
    return size;
}

const char *kova_obs_ring_worker_path(uint32_t id) {
    if (!obs_enter()) return NULL;
    const char *path = find_writer(id) ? obs.path : NULL;
    obs_leave();
    return path;
}

bool kova_obs_ring_is_frozen(void) { return false; }

static bool sync_capture(uint32_t kind, uint64_t task, const char *path, kova_obs_freeze_summary_t *out) {
    kova_obs_capture_ticket_t t;
    kova_obs_capture_result_t r = {0};
    if (obs_request(kind, task, path, &t)) return false;
    int rc = kova_obs_wait_persisted(t.capture_epoch, t.requested_mono_ns + 2000000000, &r);
    if (out) *out = (kova_obs_freeze_summary_t){(uint32_t)t.capture_epoch, r.participating,
        r.persistence_errors, r.retained, r.overwritten};
    return rc == KOVA_OBS_OK;
}

bool kova_obs_ring_freeze(uint32_t kind, uint64_t task, kova_obs_freeze_summary_t *out) {
    return sync_capture(kind, task, NULL, out);
}

bool kova_obs_ring_dump_to_file(const char *path) {
    return path && *path && strlen(path) < sizeof(ctrl.output) && sync_capture(0, 0, path, NULL);
}

static void shutdown_pool(bool reset) {
    while (atomic_flag_test_and_set(&lifecycle)) obs_sleep();
    if (online()) {
        if (!reset && exit_path[0]) kova_obs_ring_dump_to_file(exit_path);
        else if (!reset && live() && !obs.legacy && !obs_pending())
            (void)kova_obs_request_capture(0, 0, NULL);
        atomic_fetch_add(&lifetime, 1); // Even epochs are closed.
        while (atomic_load(&control_active)) obs_sleep();
        for (uint32_t i = 0; i < obs.workers; ++i)
            while (atomic_load(&writer_guards[i].active)) obs_sleep();
        obs_stop();
        local.guard = NULL;
        local.writer = NULL;
        kova_obs_install_safepoint(0, 0);
        if (reset) remove(obs.path);
#ifdef _WIN32
        bool opened = fatal_file != INVALID_HANDLE_VALUE;
        if (opened) CloseHandle(fatal_file);
#else
        bool opened = fatal_file >= 0;
        if (opened) close(fatal_file);
#endif
        if (opened && (reset || !atomic_load(&fatal_written))) remove(fatal_path);
        free_pool();
        ++kova_obs_epoch;
    }
    atomic_flag_clear(&lifecycle);
}

void kova_obs_ring_shutdown(void) { shutdown_pool(false); }
void kova_obs_ring_test_reset(void) { shutdown_pool(true); }

#ifdef _MSC_VER
static void kova_obs_start(void);
#pragma section(".CRT$XCU", read)
__declspec(allocate(".CRT$XCU")) void (__cdecl *const kova_obs_initializer)(void) = kova_obs_start;
#else
__attribute__((constructor))
#endif
static void kova_obs_start(void) {
    const char *path = getenv("KOVA_OBS_DUMP_ON_EXIT");
    if (path && *path && strlen(path) < sizeof(exit_path) && kova_obs_ring_acquire_worker(0)) {
        strcpy(exit_path, path);
        atexit(kova_obs_ring_shutdown);
    }
}

static void snapshot_push(obs_snapshot_t *snap, kova_obs_record_t rec) {
    kova_obs_decoded_snapshot_t *out = snap->out;
    if (out->count == out->capacity) {
        const kova_obs_record_t *old = &out->slots[snap->head];
        if (old->event_kind == KOVA_OBS_EV_TIME_EPOCH) snap->first_epoch = old->arg0;
    } else ++out->count;
    out->slots[snap->head] = rec;
    if (++snap->head == out->capacity) snap->head = 0;
    if (rec.event_kind == KOVA_OBS_EV_TIME_EPOCH) snap->epoch = rec.arg0;
}

void obs_snapshot_append(obs_snapshot_t *snap, const kova_obs_header_v3_t *f,
                         uint32_t ordinal, kova_obs_record_t record, const obs_identity_v3_t *id) {
    // Legacy snapshots can represent only 32-bit task IDs.
    if (record.task_id) {
        if (id->token != record.task_id || id->task_id64 > UINT32_MAX) {
            record.flags |= KOVA_OBS_IDENTITY_UNKNOWN;
            record.task_id = 0;
        } else record.task_id = (uint32_t)id->task_id64;
    }
    if (!snap->out->capacity) return;
    if (!ordinal) {
        uint64_t anchor = f->retained.valid ? f->retained.epoch_ticks : 0;
        if (!snap->out->count) snap->first_epoch = snap->epoch = anchor;
        else if (anchor != snap->epoch && record.event_kind != KOVA_OBS_EV_TIME_EPOCH)
            snapshot_push(snap, (kova_obs_record_t){.event_kind=KOVA_OBS_EV_TIME_EPOCH,
                .arg0=anchor, .flags=anchor ? 0 : KOVA_OBS_TIME_UNKNOWN});
    }
    if (!snap->epoch && record.event_kind != KOVA_OBS_EV_TIME_EPOCH)
        record.flags |= KOVA_OBS_TIME_UNKNOWN;
    snapshot_push(snap, record);
}

static void reverse_records(kova_obs_record_t *slots, size_t n) {
    for (size_t i = 0; i < n / 2; ++i) {
        kova_obs_record_t tmp = slots[i];
        slots[i] = slots[n-1-i];
        slots[n-1-i] = tmp;
    }
}

void obs_snapshot_finish(obs_snapshot_t *snap) {
    kova_obs_decoded_snapshot_t *out = snap->out;
    if (!out->count) return;
    if (snap->head && snap->head < out->count) {
        reverse_records(out->slots, snap->head);
        reverse_records(out->slots + snap->head, out->count - snap->head);
        reverse_records(out->slots, out->count);
    }
    if (out->header.origin_ticks != snap->first_epoch) {
        out->header.origin_ticks = snap->first_epoch;
        out->header.origin_unix_ns = 0;
    }
}

// Compatibility inspection is restricted to quiescent workers. Pin the
// current epoch to prevent recycling during the ordered copy.
bool kova_obs_ring_read_worker_snapshot(uint32_t id, kova_obs_decoded_snapshot_t *out) {
    kova_obs_reader_t *r;
    if (!out || (out->capacity && !out->slots) || kova_obs_reader_acquire(&r)) return false;
    obs_writer_t *w = find_writer(id);
    if (w) {
        out->header = w->header;
        out->count = 0;
        obs_snapshot_t snap = {.out=out};
        uint64_t after = 0;
        for (uint32_t n = 0; n < obs.depth && out->capacity; ++n) {
            obs_segment_t *best = NULL;
            for (uint32_t j = 0; j < obs.depth; ++j) {
                obs_segment_t *s = w->segments[j];
                uint32_t state = atomic_load(&s->state);
                if (state == OBS_SEG_FREE || state == OBS_SEG_RETIRED) continue;
                if (s->frame.segment_gen > after && (!best || s->frame.segment_gen < best->frame.segment_gen))
                    best = s;
            }
            if (!best) break;
            after = best->frame.segment_gen;
            for (uint32_t j = 0; j < best->frame.record_count; ++j) {
                uint32_t i = best->frame.record_count == obs.slots ? obs_index(best, j) : j;
                obs_snapshot_append(&snap, &best->frame, j, best->records[i], &best->ids[i]);
            }
        }
        obs_snapshot_finish(&snap);
    }
    kova_obs_reader_release(r);
    return w != NULL;
}

static bool kova_obs_merged(const kova_obs_ring_header_t *h) {
    return h->worker_id == UINT32_MAX && h->next_seq == h->slot_count && h->slot_count >= 2;
}

static bool kova_obs_snapshot(const kova_obs_ring_header_t *h, FILE *file,
                              kova_obs_decoded_snapshot_t *out) {
    if (!out || (out->capacity && !out->slots))
        return false;
    uint64_t seq = h->next_seq;
    uint32_t cap = h->slot_count;
    uint64_t kept = file && kova_obs_merged(h) ? seq : (seq < cap ? seq : cap - 1);
    size_t count = kept < out->capacity ? (size_t)kept : out->capacity;
    out->count = 0;
    // An interrupted writer can finish one spare slot. Derive both counters
    // from one publication and avoid reading a concurrently updated counter.
    memcpy(&out->header, h, offsetof(kova_obs_ring_header_t, next_seq));
    memcpy(&out->header.origin_ticks, &h->origin_ticks,
           offsetof(kova_obs_ring_header_t, dropped_events) - offsetof(kova_obs_ring_header_t, origin_ticks));
    out->header.next_seq = seq;
    out->header.dropped_events = file ? h->dropped_events : seq - kept;
    out->header.slot_bytes = h->slot_bytes;
    out->header.clock_kind = h->clock_kind;
    out->header.flags = h->flags;
    size_t start = (seq - count) % cap;
    while (out->count < count) {
        size_t n = count - out->count;
        if (n > cap - start)
            n = cap - start;
        kova_obs_record_t *dst = out->slots + out->count;
        if (file) {
            if (fseek(file, (long)(sizeof(*h) + start * sizeof(*dst)), SEEK_SET) ||
                fread(dst, sizeof(*dst), n, file) != n)
                return false;
        } else {
            const kova_obs_record_t *slots = (const void *)(h + 1);
            memcpy(dst, slots + start, n * sizeof(*dst));
        }
        out->count += n;
        start = 0;
    }
    return true;
}

bool kova_obs_ring_decode_file(const char *path, kova_obs_decoded_snapshot_t *out) {
    FILE *file = path ? fopen(path, "rb") : NULL;
    if (!file)
        return false;
    kova_obs_ring_header_t h;
    if (fread(&h, 4, 1, file) && !memcmp(h.magic, "KBND", 4)) {
        fclose(file);
        return obs_bundle_decode_single(path, out);
    }
    rewind(file);
    bool ok = fread(&h, sizeof(h), 1, file) == 1 && !memcmp(h.magic, KOVA_OBS_RING_MAGIC, 4) &&
              h.abi_major == KOVA_OBS_ABI_MAJOR && h.abi_minor == KOVA_OBS_ABI_MINOR &&
              h.header_bytes == sizeof(h) && h.slot_bytes == sizeof(kova_obs_record_t) &&
              h.registry_version == KOVA_OBS_REGISTRY_VERSION && h.build_id_len <= sizeof(h.build_id) &&
              (kova_obs_merged(&h) || h.slot_count >= KOVA_OBS_RING_DEFAULT_SLOTS) &&
              h.slot_count <= KOVA_OBS_RING_MAX_SLOTS &&
              (h.flags & KOVA_OBS_FLAG_FROZEN) && !fseek(file, 0, SEEK_END) &&
              ftell(file) == (long)kova_obs_bytes(h.slot_count) && kova_obs_snapshot(&h, file, out);
    fclose(file);
    return ok;
}

// llvm_lower_link still forces these two archive roots in recording builds.
// Keep only private references to v2 entry points until the compiler switches
// its -u list. Neither name provides a callable v1 API.
#if defined(__GNUC__)
#pragma GCC visibility push(hidden)
#endif
void (*const kova_obs_emit_slot)(uint16_t, uint16_t, uint32_t, uint32_t, uint64_t, uint64_t) = kova_obs_emit;
uint32_t (*const kova_obs_slot_expand_v1)(uintptr_t) = kova_obs_pc_to_loc_rva;
#if defined(__GNUC__)
#pragma GCC visibility pop
#endif

void kova_obs_crash_publish(uint32_t trap, uint64_t task) {
    if (!obs_enter()) return;
    uint32_t empty = 0;
    if (atomic_compare_exchange_strong(&ctrl.fatal_state, &empty, 1)) {
        ctrl.fatal.epoch = atomic_load(&ctrl.request);
        ctrl.fatal.task = task;
        ctrl.fatal.trap = trap;
        ctrl.fatal.durable = atomic_load(&ctrl.durable);
        ctrl.fatal.recovery = ctrl.fatal.durable ? 2 : 1;
        if (live()) {
            obs_writer_t *w = local.writer;
            ctrl.fatal.producer = (kova_obs_producer_key_t){w->header.worker_id,
                atomic_load(&w->generation), obs.incarnation};
            ctrl.fatal.sequence = atomic_load(&w->published);
        }
        atomic_store(&ctrl.fatal_state, 2);
    }
    obs_leave();
}

int kova_obs_crash_flush_best_effort(uint64_t deadline) {
    if (!obs_enter()) return KOVA_OBS_CLOSED;
    int status = KOVA_OBS_PARTIAL;
    uint64_t now = kova_obs_mono_ns();
    if (atomic_load(&ctrl.fatal_state) == 2 && now && now < deadline) {
#ifdef _WIN32
        DWORD bytes;
        bool ok = WriteFile(fatal_file, &ctrl.fatal, sizeof(ctrl.fatal), &bytes, NULL) &&
                  bytes == sizeof(ctrl.fatal) && FlushFileBuffers(fatal_file);
#else
        bool ok = pwrite(fatal_file, &ctrl.fatal, sizeof(ctrl.fatal), 0) == sizeof(ctrl.fatal) &&
                  !fsync(fatal_file);
#endif
        if (ok) atomic_store(&fatal_written, true);
        status = ok ? KOVA_OBS_OK : KOVA_OBS_IO_ERROR;
    }
    obs_leave();
    return status;
}
