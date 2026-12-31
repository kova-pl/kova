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

_Static_assert(KOVA_ATOMIC_ALWAYS_LOCK_FREE(uint64_t, ATOMIC_LLONG_LOCK_FREE) &&
               KOVA_ATOMIC_ALWAYS_LOCK_FREE(unsigned int, ATOMIC_INT_LOCK_FREE),
               "lock-free ring counters required");
enum { MAX_TOTAL_BYTES = KOVA_OBS_RING_MAX_TOTAL_BYTES };
_Static_assert(MAX_TOTAL_BYTES == 4u * 1024u * 1024u,
               "observation ring cap must match the runtime contract");
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KOBS requires little-endian stores"
#endif

#define KOVA_OBS_FROZEN (1u << 31)
#define KOVA_OBS_MAX_WORKERS (KOVA_OBS_RING_MAX_TOTAL_BYTES / (128u * 1024u))
typedef struct {
    atomic_bool writing;
    uint64_t epoch_ticks, oldest_epoch;
    char path[4096];
    kova_obs_ring_header_t *hdr;
} kova_obs_mapping_t;

static kova_obs_mapping_t kova_obs_workers[KOVA_OBS_MAX_WORKERS];
// The high bit seals registration. The low bits publish initialized mappings.
static _Atomic(uint32_t) kova_obs_state;
static atomic_flag kova_obs_registering = ATOMIC_FLAG_INIT;
static uint32_t kova_obs_capacity;
static _Atomic(uint32_t) kova_obs_epoch = 1;
static uint64_t kova_obs_incarnation;
static kova_obs_ring_header_t kova_obs_template;
static _Thread_local struct {
    kova_obs_mapping_t *mapping;
    uint32_t epoch;
} kova_obs_local;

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

static uint64_t kova_obs_now(void) {
#ifdef _WIN32
    LARGE_INTEGER ticks, freq;
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&ticks);
    return ticks.QuadPart / freq.QuadPart * 1000000000ull +
           ticks.QuadPart % freq.QuadPart * 1000000000ull / freq.QuadPart;
#elif defined(__APPLE__)
    // Both the header origin and event deltas use the same monotonic
    // nanosecond clock, without a timespec conversion per publication.
    return clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW);
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        return 0;
    return (uint64_t)ts.tv_sec * 1000000000u + ts.tv_nsec;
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

static void kova_obs_unmap(kova_obs_mapping_t *m, bool discard) {
#ifdef _WIN32
    UnmapViewOfFile(m->hdr);
    if (discard)
        DeleteFileA(m->path);
#else
    munmap(m->hdr, kova_obs_bytes(m->hdr->slot_count));
    if (discard)
        unlink(m->path);
#endif
    m->hdr = NULL;
}

bool kova_obs_ring_init(uint64_t incarnation, const uint8_t run_id[16]) {
    if (atomic_load(&kova_obs_state) || kova_obs_capacity)
        return false;
    const char *s = getenv("KOVA_OBS_RING_SLOTS");
    unsigned long count = KOVA_OBS_RING_DEFAULT_SLOTS;
    if (s && *s) {
        char *end;
        count = strtoul(s, &end, 10);
        if (*end || count < KOVA_OBS_RING_DEFAULT_SLOTS || count > KOVA_OBS_RING_MAX_SLOTS)
            return false;
    }
    kova_obs_incarnation = incarnation;
    kova_obs_ring_header_t *h = &kova_obs_template;
    *h = (kova_obs_ring_header_t){
        .magic = KOVA_OBS_RING_MAGIC, .abi_major = KOVA_OBS_ABI_MAJOR, .abi_minor = KOVA_OBS_ABI_MINOR,
        .header_bytes = sizeof(*h), .registry_version = KOVA_OBS_REGISTRY_VERSION,
        .ticks_per_second = 1000000000, .origin_ticks = kova_obs_now(),
        .slot_count = (uint32_t)count, .slot_bytes = sizeof(kova_obs_record_t),
        .clock_kind = KOVA_OBS_CLOCK_MONOTONIC_NS,
    };
#ifdef _WIN32
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    h->origin_unix_ns = ((((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime) - 116444736000000000ull) * 100;
#else
    struct timespec ts;
    if (!clock_gettime(CLOCK_REALTIME, &ts))
        h->origin_unix_ns = (uint64_t)ts.tv_sec * 1000000000u + ts.tv_nsec;
#endif
#if defined(__aarch64__) || defined(_M_ARM64)
    h->machine = KOVA_OBS_MACHINE_AARCH64;
#elif defined(__x86_64__) || defined(_M_X64)
    h->machine = KOVA_OBS_MACHINE_X86_64;
#endif
    kova_obs_image();
    if (run_id)
        memcpy(h->run_id, run_id, sizeof(h->run_id));
    else {
        memcpy(h->run_id, &incarnation, 8);
        memcpy(h->run_id + 8, &h->origin_unix_ns, 8);
    }
    kova_obs_capacity = (uint32_t)count;
    return true;
}

size_t kova_obs_ring_mapped_bytes(void) {
    return (atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN) * kova_obs_bytes(kova_obs_capacity);
}

static kova_obs_mapping_t *kova_obs_find(uint32_t id) {
    uint32_t count = atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN;
    for (uint32_t i = 0; i < count; ++i)
        if (kova_obs_workers[i].hdr && kova_obs_workers[i].hdr->worker_id == id)
            return &kova_obs_workers[i];
    return NULL;
}

const char *kova_obs_ring_worker_path(uint32_t id) {
    kova_obs_mapping_t *m = kova_obs_find(id);
    return m ? m->path : NULL;
}

static kova_obs_mapping_t *kova_obs_register(uint32_t id) {
    uint32_t count = atomic_load(&kova_obs_state);
    if (count & KOVA_OBS_FROZEN)
        return NULL;
    if (!kova_obs_capacity && !kova_obs_ring_init(kova_obs_now(), NULL))
        return NULL;
    kova_obs_mapping_t *m = kova_obs_find(id);
    if (m)
        return m;
    size_t bytes = kova_obs_bytes(kova_obs_capacity);
    if (count >= KOVA_OBS_RING_MAX_TOTAL_BYTES / bytes)
        return NULL;
    m = &kova_obs_workers[count];
    while (atomic_exchange(&m->writing, true)) {
    }
    if (!kova_obs_map(m, id, bytes)) {
        atomic_store(&m->writing, false);
        return NULL;
    }
    kova_obs_ring_header_t *h = m->hdr;
    *h = kova_obs_template;
    h->worker_id = id;
    m->oldest_epoch = m->epoch_ticks = h->origin_ticks;
    if (!atomic_compare_exchange_strong(&kova_obs_state, &count, count + 1)) {
        kova_obs_unmap(m, true);
        atomic_store(&m->writing, false);
        return NULL;
    }
    atomic_store(&m->writing, false);
    return m;
}

// Keep the producer dependency in this optional archive member. The
// producer itself never references the ring or pulls its TLS into off builds.
extern void kova_obs_install_safepoint(uintptr_t, uint32_t);
extern void keel_mem_warn_arena_bloat(uintptr_t, int64_t, int64_t);

bool kova_obs_ring_binding_live(void) {
    return live() || (kova_obs_local.mapping &&
           kova_obs_local.epoch == atomic_load_explicit(&kova_obs_epoch, memory_order_acquire));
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

static void (*const kova_obs_sink)(uintptr_t) = kova_obs_forward;

kova_obs_pool_t obs;
static _Atomic uint64_t lifetime, cookies;
static _Atomic uint32_t users;
static atomic_bool online;
static _Thread_local struct {
    obs_writer_t *writer;
    uint64_t lifetime, cookie;
    bool busy;
} local;
static kova_obs_mapping_t backing;

// Admission precedes the lifetime check. After closing the gate shutdown
// waits only for existing calls, never for threads with idle stale TLS.
bool obs_enter(void) {
    atomic_fetch_add(&users, 1);
    if (atomic_load(&online))
        return true;
    atomic_fetch_sub(&users, 1);
    return false;
}
void obs_leave(void) { atomic_fetch_sub(&users, 1); }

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
    if (!w || w > 65535 || cfg->max_readers > 64 ||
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

int kova_obs_init_v3(const kova_obs_config_v3_t *cfg, uint64_t incarnation, const uint8_t run[16]) {
    if (atomic_load(&online) || kova_obs_capacity) return KOVA_OBS_BUSY;
    if (!atomic_is_lock_free(&users) || !atomic_is_lock_free(&lifetime))
        return KOVA_OBS_UNSUPPORTED_ATOMICS;
    obs = (kova_obs_pool_t){0};
    if (!cfg || cfg->abi_size < sizeof(*cfg) || !negotiate(cfg)) return KOVA_OBS_NO_BUDGET;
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
    memcpy(obs.path, backing.path, sizeof(obs.path));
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
#ifdef _WIN32
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    h->origin_unix_ns = ((((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime) - 116444736000000000ull) * 100;
#else
    struct timespec ts;
    if (!clock_gettime(CLOCK_REALTIME, &ts))
        h->origin_unix_ns = (uint64_t)ts.tv_sec * 1000000000u + ts.tv_nsec;
#endif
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
            s->records = (void *)(p + 4096);
            s->ids = (void *)(s->records + obs.slots);
            s->ext = (void *)(s->ids + obs.slots);
            atomic_init(&s->state, OBS_SEG_FREE);
        }
    }
    if (!obs_start()) { free_pool(); return KOVA_OBS_NO_BUDGET; }
    atomic_fetch_add(&lifetime, 1);
    atomic_store(&online, true);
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

static void seal(obs_writer_t *w, obs_segment_t *s, uint64_t epoch) {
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
        seal(w, old, cut ? request : 0);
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
    if (!local.writer || local.busy || !obs_enter()) return;
    if (live()) {
        local.busy = true;
        uint64_t request = atomic_load_explicit(&ctrl.request, memory_order_acquire);
        if (local.writer->seen != request) rotate(local.writer, request);
        local.busy = false;
    }
    obs_leave();
}

static bool live(void) {
    return local.writer && local.lifetime == atomic_load(&lifetime) && atomic_load(&online);
}

void kova_obs_unbind_v3(void) {
    if (obs_enter()) {
        if (live()) {
            obs_writer_t *w = local.writer;
            uint64_t request = atomic_load(&ctrl.request);
            bool cut = request != w->seen;
            seal(w, w->segments[w->active], cut ? request : 0);
            if (cut) atomic_store(&w->ack, request);
            w->seen = request;
            kova_obs_install_safepoint(0, 0);
            atomic_store(&w->owner, 0);
        }
        obs_leave();
    }
    local.writer = NULL;
}

int kova_obs_bind_v3(uint32_t id, kova_obs_producer_key_t *out) {
    if (!obs_enter()) return KOVA_OBS_CLOSED;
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
        local.lifetime = atomic_load(&lifetime);
        local.cookie = cookie;
        local.writer = w;
        kova_obs_install_safepoint((uintptr_t)&kova_obs_sink, 0);
    }
    if (out) *out = (kova_obs_producer_key_t){id, atomic_load(&w->generation), obs.incarnation};
    rc = KOVA_OBS_OK;
done:
    obs_leave();
    return rc;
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
    if (id && gen < (1u << 18)) {
        s->ids[i] = *id;
        s->ids[i].token = r.task_id = ((uint32_t)gen << 14) | i;
    } else if (id) {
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
    if (!local.writer || !obs_enter()) return;
    if (!live()) goto done;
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
    obs_leave();
}

void kova_obs_emit_at(uint64_t now, const kova_obs_record_t *r, const obs_identity_v3_t *id,
                      const obs_extension_v3_t *ext) {
    if (r) emit_at(now, *r, id, ext, true);
}

static void close_pool(void) {
    atomic_store(&online, false);
    while (atomic_load(&users)) obs_sleep();
    obs_stop();
    local.writer = NULL;
    kova_obs_install_safepoint(0, 0);
    free_pool();
}

// A CLI may start with a Kova producer before any explicit worker bind.
// Install only a callback cell at startup. The first record goes through
// the same lazy bind as a direct C emission and replaces this cell.
static void kova_obs_first_record(uintptr_t address) {
    kova_obs_record_t slot;
    memcpy(&slot, (const void *)address, sizeof(slot));
    kova_obs_emit(slot.event_kind, slot.flags, slot.task_id, slot.loc_id, slot.arg0, slot.arg1);
}

#ifdef _MSC_VER
static void kova_obs_start(void);
#pragma section(".CRT$XCU", read)
__declspec(allocate(".CRT$XCU")) void (__cdecl *const kova_obs_initializer)(void) = kova_obs_start;
#else
__attribute__((constructor))
#endif
static void kova_obs_start(void) {
    static void (*const first)(uintptr_t) = kova_obs_first_record;
    const char *path = getenv("KOVA_OBS_DUMP_ON_EXIT");
    if (path && *path)
        kova_obs_install_safepoint((uintptr_t)&first, 0);
}

static char *kova_obs_exit_path;

static void kova_obs_exit_dump(void) {
    if (!kova_obs_exit_path)
        return;
    kova_obs_ring_dump_to_file(kova_obs_exit_path);
#ifndef _WIN32
    // Unlink without unmapping memory still in use by other threads.
    uint32_t count = atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN;
    for (uint32_t i = 0; i < count; ++i)
        if (!(kova_obs_workers[i].hdr->flags & KOVA_OBS_FLAG_FROZEN))
            unlink(kova_obs_workers[i].path);
#endif
}

static const kova_obs_ring_header_t *kova_obs_bind(uint32_t id, const char *path, bool automatic) {
    while (atomic_flag_test_and_set(&kova_obs_registering)) {
    }
    if (path && *path && !kova_obs_exit_path) {
        char *copy = malloc(strlen(path) + 1);
        if (copy && !atexit(kova_obs_exit_dump))
            kova_obs_exit_path = strcpy(copy, path);
        else
            free(copy);
    }
    if (automatic)
        while (kova_obs_find(id))
            ++id;
    kova_obs_local.mapping = kova_obs_register(id);
    kova_obs_local.epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_acquire);
    const kova_obs_ring_header_t *hdr = kova_obs_local.mapping ? kova_obs_local.mapping->hdr : NULL;
    atomic_flag_clear(&kova_obs_registering);
    kova_obs_install_safepoint(kova_obs_local.mapping ? (uintptr_t)&kova_obs_sink : 0, 0);
    return hdr;
}

const kova_obs_ring_header_t *kova_obs_ring_acquire_worker(uint32_t id) {
    return kova_obs_bind(id, getenv("KOVA_OBS_DUMP_ON_EXIT"), false);
}

bool kova_obs_ring_is_frozen(void) {
    return (atomic_load(&kova_obs_state) & KOVA_OBS_FROZEN) != 0;
}

// Use native atomic accesses without placing atomic types in the file ABI.
static uint64_t kova_obs_published(const kova_obs_ring_header_t *h) {
#ifdef _MSC_VER
    return (uint64_t)InterlockedCompareExchange64((volatile LONG64 *)&h->next_seq, 0, 0);
#else
    return __atomic_load_n(&h->next_seq, __ATOMIC_ACQUIRE);
#endif
}

static void kova_obs_append(kova_obs_mapping_t *m, kova_obs_record_t record) {
    kova_obs_ring_header_t *h = m->hdr;
    uint64_t seq = kova_obs_published(h);
    kova_obs_record_t *slots = (void *)(h + 1);
    kova_obs_record_t *dst = &slots[seq % h->slot_count];
    // The spare slot is already outside the retained window. Remember
    // its epoch before overwriting it so wrapped snapshots stay absolute.
    if (seq >= h->slot_count && dst->event_kind == KOVA_OBS_EV_TIME_EPOCH)
        m->oldest_epoch = dst->arg0;
    *dst = record;
    if (seq >= h->slot_count - 1)
        h->dropped_events = seq - h->slot_count + 2;
#ifdef _MSC_VER
    InterlockedExchange64((volatile LONG64 *)&h->next_seq, (LONG64)(seq + 1));
#else
    __atomic_store_n(&h->next_seq, seq + 1, __ATOMIC_RELEASE);
#endif
}

static void kova_obs_write(kova_obs_mapping_t *m, kova_obs_record_t record) {
    uint64_t now = kova_obs_now();
    if (now - m->epoch_ticks >= 0xf0000000u) {
        kova_obs_append(m, (kova_obs_record_t){.event_kind = KOVA_OBS_EV_TIME_EPOCH, .arg0 = now});
        m->epoch_ticks = now;
        // Never write a second slot across a concurrent freeze.
        if (record.event_kind != KOVA_OBS_EV_RING_FREEZE && kova_obs_ring_is_frozen())
            return;
    }
    record.delta_ticks = (uint32_t)(now - m->epoch_ticks);
    kova_obs_append(m, record);
}

void kova_obs_emit(uint16_t kind, uint16_t flags, uint32_t task, uint32_t loc, uint64_t arg0, uint64_t arg1) {
    if (local.writer) {
        emit_at(kova_obs_mono_ns(), (kova_obs_record_t){0, kind, flags, task, loc, arg0, arg1}, NULL, NULL, false);
        return;
    }
    if (!kova_obs_ring_binding_live()) {
        const char *path = getenv("KOVA_OBS_DUMP_ON_EXIT");
        if (!path || !*path || !kova_obs_bind(0, path, true))
            return;
    }
    kova_obs_mapping_t *m = kova_obs_local.mapping;
    if (kova_obs_ring_is_frozen())
        return;
    while (atomic_exchange(&m->writing, true)) {
    }
    if (!kova_obs_ring_is_frozen() && kova_obs_ring_binding_live() && m->hdr)
        kova_obs_write(m, (kova_obs_record_t){0, kind, flags, task, loc, arg0, arg1});
    atomic_store(&m->writing, false);
}

static uint64_t kova_obs_retained(uint64_t seq, uint32_t capacity) {
    return seq < capacity ? seq : capacity - 1;
}

bool kova_obs_ring_freeze(uint32_t kind, uint64_t task, kova_obs_freeze_summary_t *out) {
    uint32_t count = atomic_fetch_or(&kova_obs_state, KOVA_OBS_FROZEN);
    if (count & KOVA_OBS_FROZEN)
        return false;
    uint32_t epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_acquire);
    kova_obs_freeze_summary_t summary = {.epoch = epoch, .workers = count};
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_ring_header_t *h = kova_obs_workers[i].hdr;
        // Never wait for an interrupted worker or overwrite its spare slot.
        // Idle rings can include the trigger as a final lifecycle record.
        kova_obs_mapping_t *m = &kova_obs_workers[i];
        if (!atomic_exchange(&m->writing, true)) {
            kova_obs_write(m, (kova_obs_record_t){.event_kind = KOVA_OBS_EV_RING_FREEZE,
                                                 .task_id = (uint32_t)task, .arg0 = kind, .arg1 = task});
            atomic_store(&m->writing, false);
        }
        uint64_t seq = kova_obs_published(h);
        uint64_t kept = kova_obs_retained(seq, h->slot_count);
        summary.retained += kept;
        summary.dropped += seq - kept;
        h->flags = KOVA_OBS_FLAG_FROZEN;
    }
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_ring_header_t *h = kova_obs_workers[i].hdr;
#ifdef _WIN32
        if (!FlushViewOfFile(h, 0))
            ++summary.flush_errors;
#else
        if (msync(h, kova_obs_bytes(h->slot_count), MS_SYNC))
            ++summary.flush_errors;
#endif
    }
    if (out)
        *out = summary;
    return !summary.flush_errors;
}

static void kova_obs_close(bool reset) {
    if (atomic_load(&online)) { close_pool(); return; }
    while (atomic_flag_test_and_set(&kova_obs_registering)) {
    }
    uint32_t count = atomic_fetch_or(&kova_obs_state, KOVA_OBS_FROZEN) & ~KOVA_OBS_FROZEN;
    uint32_t next_epoch = atomic_load_explicit(&kova_obs_epoch, memory_order_relaxed) + 1;
    if (!next_epoch)
        next_epoch = 1;
    atomic_store_explicit(&kova_obs_epoch, next_epoch, memory_order_release);
    kova_obs_install_safepoint(0, 0);
    kova_obs_local.mapping = NULL;
    for (uint32_t i = 0; i < count; ++i) {
        kova_obs_mapping_t *m = &kova_obs_workers[i];
        while (atomic_exchange(&m->writing, true)) {
        }
        if (m->hdr)
            kova_obs_unmap(m, reset || !(m->hdr->flags & KOVA_OBS_FLAG_FROZEN));
        atomic_store(&m->writing, false);
    }
    kova_obs_image_base = kova_obs_exec_start = kova_obs_exec_end = 0;
    kova_obs_capacity = 0;
    atomic_store(&kova_obs_state, 0);
    atomic_flag_clear(&kova_obs_registering);
}

void kova_obs_ring_shutdown(void) {
    if (kova_obs_exit_path)
        kova_obs_ring_dump_to_file(kova_obs_exit_path);
    kova_obs_close(false);
}
void kova_obs_ring_test_reset(void) { kova_obs_close(true); }

typedef struct {
    uint64_t ticks;
    size_t order;
    kova_obs_record_t record;
} kova_obs_timed_record_t;

static int kova_obs_compare(const void *left, const void *right) {
    const kova_obs_timed_record_t *a = left, *b = right;
    if (a->ticks != b->ticks)
        return a->ticks < b->ticks ? -1 : 1;
    return (a->order > b->order) - (a->order < b->order);
}

static bool kova_obs_save(const char *path, kova_obs_ring_header_t *h,
                          kova_obs_timed_record_t *events, size_t count) {
    char tmp[4096];
#ifdef _WIN32
    unsigned long pid = GetCurrentProcessId();
#else
    unsigned long pid = (unsigned long)getpid();
#endif
    int n = snprintf(tmp, sizeof(tmp), "%s.tmp.%lu", path, pid);
    if (n < 0 || (size_t)n >= sizeof(tmp))
        return false;
#ifdef _WIN32
    FILE *file = fopen(tmp, "wbx");
#else
    int fd = open(tmp, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600);
    if (fd < 0)
        return false;
    FILE *file = fdopen(fd, "wb");
    if (!file) {
        close(fd);
        unlink(tmp);
    }
#endif
    if (!file)
        return false;

    // The Kova reader skips slot zero when next_seq == slot_count.
    // Reserve it for the redundant origin, then rebase all workers together.
    kova_obs_record_t marker = {.event_kind = KOVA_OBS_EV_TIME_EPOCH, .arg0 = h->origin_ticks};
    bool ok = fwrite(h, sizeof(*h), 1, file) == 1 && fwrite(&marker, sizeof(marker), 1, file) == 1;
    uint64_t epoch = h->origin_ticks;
    uint32_t written = 1;
    for (size_t i = 0; ok && i < count; ++i) {
        uint64_t ticks = events[i].ticks;
        kova_obs_record_t r = events[i].record;
        if (ticks - epoch > UINT32_MAX) {
            marker.arg0 = epoch = ticks;
            ok = fwrite(&marker, sizeof(marker), 1, file) == 1;
            ++written;
        }
        r.delta_ticks = (uint32_t)(ticks - epoch);
        ok = ok && fwrite(&r, sizeof(r), 1, file) == 1;
        ++written;
    }
    h->next_seq = h->slot_count = written;
    ok = ok && !fseek(file, 0, SEEK_SET) && fwrite(h, sizeof(*h), 1, file) == 1;
    if (fclose(file))
        ok = false;
#ifdef _WIN32
    if (ok && MoveFileExA(tmp, path, MOVEFILE_REPLACE_EXISTING))
#else
    if (ok && !rename(tmp, path))
#endif
        return true;
    remove(tmp);
    return false;
}

bool kova_obs_ring_dump_to_file(const char *path) {
    uint32_t workers = atomic_load(&kova_obs_state) & ~KOVA_OBS_FROZEN;
    if (!path || !*path || !workers)
        return false;
    kova_obs_ring_header_t h = kova_obs_template;
    h.flags = KOVA_OBS_FLAG_FROZEN;
    h.worker_id = UINT32_MAX; // Merged file, no live writer or spare slot.
    kova_obs_timed_record_t *events = malloc(sizeof(*events) * workers * h.slot_count);
    if (!events)
        return false;
    size_t count = 0;
    for (uint32_t i = 0; i < workers; ++i) {
        kova_obs_mapping_t *m = &kova_obs_workers[i];
        while (atomic_exchange(&m->writing, true)) {
        }
        if (!m->hdr) {
            atomic_store(&m->writing, false);
            continue;
        }
        const kova_obs_record_t *slots = (const void *)(m->hdr + 1);
        uint64_t end = kova_obs_published(m->hdr);
        uint64_t start = end - kova_obs_retained(end, h.slot_count);
        h.dropped_events += start;
        uint64_t epoch = m->oldest_epoch;
        if (start && slots[(start - 1) % h.slot_count].event_kind == KOVA_OBS_EV_TIME_EPOCH)
            epoch = slots[(start - 1) % h.slot_count].arg0;
        for (uint64_t j = start; j < end; ++j) {
            kova_obs_record_t r = slots[j % h.slot_count];
            if (r.event_kind == KOVA_OBS_EV_TIME_EPOCH) {
                epoch = r.arg0;
                continue;
            }
            events[count] = (kova_obs_timed_record_t){epoch + r.delta_ticks, count, r};
            ++count;
        }
        atomic_store(&m->writing, false);
    }
    qsort(events, count, sizeof(*events), kova_obs_compare);
    // Bound the suffix including any epoch markers needed for long captures.
    size_t first = count;
    uint32_t needed = 1;
    uint64_t latest = h.origin_ticks;
    while (first) {
        uint64_t ticks = events[first - 1].ticks;
        // Pack intervals backwards. Each group beyond the origin's
        // delta range needs one marker, just as in the forward pass.
        if (ticks - h.origin_ticks > UINT32_MAX &&
            (latest == h.origin_ticks || latest - ticks > UINT32_MAX)) {
            latest = ticks;
            ++needed;
        }
        if (++needed > KOVA_OBS_RING_MAX_SLOTS)
            break;
        --first;
    }
    h.dropped_events += first;
    bool ok = first < count && kova_obs_save(path, &h, events + first, count - first);
    free(events);
    return ok;
}

static bool kova_obs_merged(const kova_obs_ring_header_t *h) {
    return h->worker_id == UINT32_MAX && h->next_seq == h->slot_count && h->slot_count >= 2;
}

static bool kova_obs_snapshot(const kova_obs_ring_header_t *h, FILE *file,
                              kova_obs_decoded_snapshot_t *out) {
    if (!out || (out->capacity && !out->slots))
        return false;
    uint64_t seq = file ? h->next_seq : kova_obs_published(h);
    uint32_t cap = h->slot_count;
    uint64_t kept = file && kova_obs_merged(h) ? seq : kova_obs_retained(seq, cap);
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

bool kova_obs_ring_read_worker_snapshot(uint32_t id, kova_obs_decoded_snapshot_t *out) {
    kova_obs_mapping_t *m = kova_obs_find(id);
    return m && kova_obs_snapshot(m->hdr, NULL, out);
}

bool kova_obs_ring_decode_file(const char *path, kova_obs_decoded_snapshot_t *out) {
    FILE *file = path ? fopen(path, "rb") : NULL;
    if (!file)
        return false;
    kova_obs_ring_header_t h;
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
