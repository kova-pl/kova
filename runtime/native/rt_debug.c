#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_debug.h"
#include "rt_crc32.h"
#include "keel/runtime/rt_internal.h"
#include "rt_atomic.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#if defined(__linux__)
#include "keel/runtime/rt_obs_stub.h"
#pragma weak keel_obs_record_process_fatal
#pragma weak keel_obs_record_global_invariant_fatal
#endif

#if defined(_WIN32)
#include <intrin.h>
#if !defined(KEEL_WASM_MINIMAL)
#include <fcntl.h>
#include <io.h>
#include <sys/stat.h>
#endif
#else
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>
extern char** environ;
#endif

#if !defined(KEEL_WASM_MINIMAL)
#include <stdlib.h>
#include <time.h>
#if !defined(_WIN32)
#include <signal.h>
#include <sys/mman.h>
#include <sys/stat.h>
#if defined(__APPLE__)
#include <sys/ucontext.h>
#else
#include <ucontext.h>
#endif
#endif
#endif

#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#elif defined(__linux__)
#include <link.h>
#include <limits.h>
#include <sys/auxv.h>
#include <sys/syscall.h>
#include <sys/uio.h>
extern const unsigned char __ehdr_start[];
#endif

_Static_assert(sizeof(keel_crash_packet_t) == 632, "fixed in-memory crash packet");
_Static_assert(KEEL_CRASH_PACKET_WIRE_SIZE == sizeof(keel_crash_packet_t) + 4,
               "crash packet wire layout");
_Static_assert(KEEL_CRASH_PACKET_V2_WIRE_SIZE == sizeof(keel_crash_packet_v2_t) + 4,
               "crash packet v2 wire layout");
_Static_assert(sizeof(keel_debug_image_record_t) == 32 + KEEL_DEBUG_IMAGE_NAME_SIZE +
               KEEL_DEBUG_IMAGE_BUILD_ID_SIZE, "crash image wire stride");
_Static_assert(sizeof(keel_crash_frame_v2_t) == 24, "crash frame wire stride");

void keel_sim_chaos_trace(keel_sim_chaos_t* chaos, uint64_t event, uint64_t subject, uint64_t detail) {
    const uint64_t fields[] = {event, subject, detail};
    uint64_t hash = chaos->transcript_hash;
    for (size_t i = 0; i < sizeof(fields) / sizeof(fields[0]); ++i) {
        for (unsigned shift = 0; shift < 64; shift += 8) {
            hash ^= (fields[i] >> shift) & UINT64_C(0xff);
            hash *= UINT64_C(1099511628211);
        }
    }
    chaos->transcript_hash = hash;
    if (chaos->on_event) chaos->on_event(chaos->on_event_arg, event, subject, detail);
}

void keel_sim_chaos_init(keel_sim_chaos_t* chaos, uint64_t seed) {
    *chaos = (keel_sim_chaos_t){
        .rng_state = seed ? seed : UINT64_C(0x517cc1b727220a95),
        .transcript_hash = UINT64_C(14695981039346656037),
    };
    keel_sim_chaos_trace(chaos, KEEL_CHAOS_SEED, seed, 0);
}

bool keel_sim_chaos_chance(keel_sim_chaos_t* chaos, uint32_t ppm) {
    if (!ppm) return false;
    uint64_t x = chaos->rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    chaos->rng_state = x;
    return (x * UINT64_C(0x2545f4914f6cdd1d)) % UINT64_C(1000000) < ppm;
}

uint64_t keel_sim_chaos_replay_hash(const keel_sim_chaos_t* chaos) {
    return chaos->transcript_hash;
}

void keel_sim_chaos_observe(keel_sim_chaos_t* chaos, keel_sim_chaos_observation_t event,
                           uint64_t subject, uint64_t detail) {
    switch (event) {
        case KEEL_SIM_CHAOS_DIRTY_LOCK: ++chaos->dirty_locks; break;
        case KEEL_SIM_CHAOS_CLEANUP_MISMATCH: ++chaos->cleanup_mismatches; break;
        case KEEL_SIM_CHAOS_DMA_OR_STACK_VIOLATION: ++chaos->dma_or_stack_violations; break;
        case KEEL_SIM_CHAOS_TRAP_ISOLATED: ++chaos->traps_isolated; break;
        case KEEL_SIM_CHAOS_CANCEL_DELIVERED: ++chaos->cancels_delivered; break;
        case KEEL_SIM_CHAOS_TRACE: break;
    }
    keel_sim_chaos_trace(chaos, event, subject, detail);
}

/* The runtime's native root is initialized lazily. Only consult it after
 * explicit preparation, or when a virtual stack proves a carrier is bound. */
static atomic_bool native_key_ready;
#if !defined(KEEL_WASM_MINIMAL) && !defined(_WIN32)
static atomic_int crash_fd = -1;
static bool prepare_crash_altstack(void);
#endif
#if defined(_WIN32)
static INIT_ONCE native_once = INIT_ONCE_STATIC_INIT;
static DWORD native_key = TLS_OUT_OF_INDEXES;

static BOOL CALLBACK init_native_key(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    native_key = TlsAlloc();
    atomic_store_explicit(&native_key_ready, native_key != TLS_OUT_OF_INDEXES, memory_order_release);
    return TRUE;
}

static void ensure_images_discovered(void);
#else
static pthread_once_t native_once = PTHREAD_ONCE_INIT;
static pthread_key_t native_key;

static void init_native_key(void) {
    atomic_store_explicit(&native_key_ready, pthread_key_create(&native_key, NULL) == 0,
                          memory_order_release);
}
#endif

bool keel_debug_prepare_thread(void) {
    keel_current_carrier_t current = keel_current_carrier();
    if (current.hooks->is_coro || keel_exec_legacy_coro(current.carrier)->fn) return false;
#if defined(_WIN32)
    ensure_images_discovered();
    if (!InitOnceExecuteOnce(&native_once, init_native_key, NULL, NULL)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           TlsSetValue(native_key, current.carrier);
#else
#if !defined(KEEL_WASM_MINIMAL)
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0 && !prepare_crash_altstack())
        return false;
#endif
    if (pthread_once(&native_once, init_native_key)) return false;
    return atomic_load_explicit(&native_key_ready, memory_order_acquire) &&
           pthread_setspecific(native_key, current.carrier) == 0;
#endif
}

#if !defined(KEEL_WASM_MINIMAL)
void keel_debug_prepare_thread_stack(void) {
#if !defined(_WIN32)
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0)
        (void)prepare_crash_altstack();
#endif
}
#endif

static bool native_is_prepared(void) {
    if (!atomic_load_explicit(&native_key_ready, memory_order_acquire)) return false;
#if defined(_WIN32)
    return TlsGetValue(native_key) != NULL;
#else
    return pthread_getspecific(native_key) != NULL;
#endif
}

static void copy_text(char* dst, size_t size, const char* src) {
    if (!src) return;
    for (size_t i = 0; i + 1 < size && src[i]; ++i) dst[i] = src[i];
}

/* Pre-registered loaded images. Writers reserve a slot once; the crash path
 * only copies already-published slots, so it never locks or consults the
 * loader. The per-slot sequence makes concurrent snapshots tear-free. */
typedef struct {
    _Atomic uint32_t version; /* 0 empty, odd writing, even published. */
    keel_debug_image_record_t record;
} image_slot_t;

static image_slot_t image_slots[KEEL_CRASH_MAX_IMAGES];
static atomic_uint image_reserved;
static atomic_uint image_published;

/* Leave room for runtime/manual registrations after loader discovery. */
#define KEEL_DEBUG_DISCOVERY_IMAGES (KEEL_CRASH_MAX_IMAGES - 8)

static bool copy_image_record(keel_debug_image_record_t* out, const image_slot_t* slot) {
    for (unsigned attempt = 0; attempt < 4; ++attempt) {
        const uint32_t before = atomic_load_explicit(&slot->version, memory_order_acquire);
        if (before == 0 || (before & 1u)) continue;
        memcpy(out, &slot->record, sizeof(*out));
        atomic_thread_fence(memory_order_acquire);
        const uint32_t after = atomic_load_explicit(&slot->version, memory_order_acquire);
        if (before == after) return true;
    }
    return false;
}

static uint32_t published_image_count(void) {
    const uint32_t count = atomic_load_explicit(&image_published, memory_order_acquire);
    return count < KEEL_CRASH_MAX_IMAGES ? count : KEEL_CRASH_MAX_IMAGES;
}

static uint32_t find_image(const char* name, uint64_t base_addr) {
    const uint32_t count = published_image_count();
    for (uint32_t index = 0; index < count; ++index) {
        keel_debug_image_record_t record;
        if (!copy_image_record(&record, &image_slots[index])) continue;
        if (record.image_id && record.base_addr == base_addr && strcmp(record.name, name) == 0)
            return record.image_id;
    }
    return 0;
}

static uint32_t publish_image(const char* name, uint64_t base_addr, uint64_t size, uint64_t slide,
                              const char* build_id, uint32_t flags) {
    const uint32_t slot = atomic_fetch_add_explicit(&image_reserved, 1, memory_order_relaxed);
    if (slot >= KEEL_CRASH_MAX_IMAGES) return 0;
    image_slot_t* entry = &image_slots[slot];
    atomic_store_explicit(&entry->version, 1, memory_order_release);
    memset(&entry->record, 0, sizeof(entry->record));
    entry->record.image_id = slot + 1;
    entry->record.flags = flags;
    entry->record.base_addr = base_addr;
    entry->record.size = size;
    entry->record.slide = slide;
    copy_text(entry->record.name, sizeof(entry->record.name), name);
    copy_text(entry->record.build_id, sizeof(entry->record.build_id), build_id);
    atomic_store_explicit(&entry->version, 2, memory_order_release);

    uint32_t published = atomic_load_explicit(&image_published, memory_order_acquire);
    while (slot + 1 > published &&
           !atomic_compare_exchange_weak_explicit(&image_published, &published, slot + 1,
                                                  memory_order_release, memory_order_acquire)) {
    }
    return entry->record.image_id;
}

bool keel_debug_register_image(const char* name, uint64_t base_addr, uint64_t size,
                               const char* build_id) {
    if (!name || !*name || !base_addr) return false;
    if (find_image(name, base_addr)) return true;
    return publish_image(name, base_addr, size, 0, build_id, 0) != 0;
}

#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT) && (defined(__APPLE__) || defined(__linux__))
static const char* discovery_image_name(const char* path) {
    /* Keep a usable symbol-store name even if a long worktree path does
     * not fit in the frozen record. */
    if (strlen(path) < KEEL_DEBUG_IMAGE_NAME_SIZE) return path;
    const char* basename = strrchr(path, '/');
    return basename && basename[1] ? basename + 1 : path;
}
#endif

#if defined(__APPLE__) || defined(__linux__)
static void hex_bytes(char* out, size_t size, const uint8_t* bytes, size_t count) {
    static const char digits[] = "0123456789abcdef";
    if (size == 0) return;
    size_t used = 0;
    for (size_t index = 0; index < count && used + 2 < size; ++index) {
        out[used++] = digits[bytes[index] >> 4];
        out[used++] = digits[bytes[index] & 0x0f];
    }
    out[used] = '\0';
}

/* Use the same ELF range checks in the Linux loader and the native C tests. */
typedef struct {
    uint64_t offset;
    uint64_t vaddr;
    uint64_t filesz;
    uint64_t memsz;
} elf_file_mapping_t;

static bool elf_file_range_vaddr(const elf_file_mapping_t* load, uint64_t offset,
                                 uint64_t size, uint64_t* vaddr) {
    if (offset < load->offset || load->filesz > load->memsz ||
        load->filesz > UINT64_MAX - load->offset || load->filesz > UINT64_MAX - load->vaddr)
        return false;

    const uint64_t delta = offset - load->offset;
    if (delta > load->filesz || size > load->filesz - delta) return false;
    *vaddr = load->vaddr + delta;
    return true;
}

__attribute__((visibility("hidden")))
const uint8_t* keel_debug_elf_note_data(uintptr_t slide, const elf_file_mapping_t* note,
                                       const elf_file_mapping_t* load, bool readable) {
    uint64_t vaddr;
    if (!readable || !note->filesz || note->filesz > note->memsz ||
        !elf_file_range_vaddr(load, note->offset, note->filesz, &vaddr) || vaddr != note->vaddr ||
        vaddr > UINTPTR_MAX - slide)
        return NULL;

    if (load->memsz > UINT64_MAX - load->vaddr ||
        note->memsz > load->memsz - (vaddr - load->vaddr))
        return NULL;

    const uintptr_t address = slide + (uintptr_t)vaddr;
    if (note->memsz > UINTPTR_MAX - address) return NULL;
    return (const uint8_t*)address;
}

__attribute__((visibility("hidden")))
bool keel_debug_elf_phdr_load_bias(uintptr_t phdr_addr, uint64_t phoff, size_t phnum, size_t phent,
                                  const elf_file_mapping_t* load, uintptr_t* slide) {
    if (!phnum || !phent || phnum > SIZE_MAX / phent) return false;

    uint64_t vaddr;
    if (!elf_file_range_vaddr(load, phoff, phnum * phent, &vaddr) || vaddr > phdr_addr)
        return false;

    *slide = phdr_addr - (uintptr_t)vaddr;
    return true;
}

static bool elf_note_aligned_end(size_t start, uint32_t length, size_t alignment,
                                 size_t remaining, size_t* end) {
    if (length > remaining - start) return false;
    const size_t unaligned_end = start + length;
    const size_t padding = (alignment - unaligned_end % alignment) % alignment;
    if (padding > remaining - unaligned_end) return false;
    *end = unaligned_end + padding;
    return true;
}

__attribute__((visibility("hidden")))
void keel_debug_elf_note_build_id(const uint8_t* note, size_t remaining, uint64_t segment_align,
                                  char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE]) {
    if (segment_align != 0 && segment_align != 1 && segment_align != 4 && segment_align != 8)
        return;
    const size_t alignment = segment_align == 8 ? 8 : 4;
    const uint32_t gnu_build_id = 3; /* NT_GNU_BUILD_ID */

    /* ELF note headers contain three native-endian words in both ELF classes. */
    uint32_t header[3];
    while (remaining >= sizeof(header)) {
        memcpy(header, note, sizeof(header));
        const uint32_t namesz = header[0], descsz = header[1], type = header[2];
        size_t desc, next;
        /* Both offsets are aligned relative to the start of this note. */
        if (!elf_note_aligned_end(sizeof(header), namesz, alignment, remaining, &desc) ||
            !elf_note_aligned_end(desc, descsz, alignment, remaining, &next))
            break;
        if (type == gnu_build_id && namesz == 4 && memcmp(note + sizeof(header), "GNU", 4) == 0 &&
            descsz <= (KEEL_DEBUG_IMAGE_BUILD_ID_SIZE - 1) / 2)
            hex_bytes(build_id, KEEL_DEBUG_IMAGE_BUILD_ID_SIZE, note + desc, descsz);
        note += next;
        remaining -= next;
    }
}

#endif

#if defined(__APPLE__)
static void scan_macho_image(const struct mach_header* header, const char* path, uint32_t flags) {
    if (!header) return;
    const bool is64 = header->magic == MH_MAGIC_64;
    const size_t command_bytes = is64 ? sizeof(struct mach_header_64) : sizeof(struct mach_header);
    const uint8_t* base = (const uint8_t*)header;
    uint64_t text_vmaddr = 0;
    uint64_t high = 0;
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE] = {0};
    const uint32_t count = header->ncmds;
    const uint8_t* cursor = base + command_bytes;
    for (uint32_t index = 0; index < count; ++index) {
        const struct load_command* command = (const struct load_command*)cursor;
        if (!command->cmdsize) break;
        if (is64 && command->cmd == LC_SEGMENT_64) {
            const struct segment_command_64* segment = (const struct segment_command_64*)command;
            if (strncmp(segment->segname, "__TEXT", sizeof(segment->segname)) == 0)
                text_vmaddr = segment->vmaddr;
            if (segment->vmaddr + segment->vmsize > high) high = segment->vmaddr + segment->vmsize;
        } else if (!is64 && command->cmd == LC_SEGMENT) {
            const struct segment_command* segment = (const struct segment_command*)command;
            if (strncmp(segment->segname, "__TEXT", sizeof(segment->segname)) == 0)
                text_vmaddr = segment->vmaddr;
            if (segment->vmaddr + segment->vmsize > high) high = segment->vmaddr + segment->vmsize;
        } else if (command->cmd == LC_UUID) {
            const struct uuid_command* uuid = (const struct uuid_command*)command;
            hex_bytes(build_id, sizeof(build_id), uuid->uuid, sizeof(uuid->uuid));
        }
        cursor += command->cmdsize;
    }
    const uintptr_t runtime_base = (uintptr_t)header;
    const uint64_t slide = text_vmaddr < runtime_base ? runtime_base - text_vmaddr : 0;
    const uint64_t size = high > text_vmaddr ? high - text_vmaddr : 0;
    const char* name = path && *path ? path : "<image>";
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    name = discovery_image_name(name);
#endif
    (void)publish_image(name, runtime_base, size, slide, build_id, flags);
}

static void discover_images(void) {
    uint32_t count = _dyld_image_count();
    if (count > KEEL_DEBUG_DISCOVERY_IMAGES) count = KEEL_DEBUG_DISCOVERY_IMAGES;
    for (uint32_t index = 0; index < count; ++index) {
        scan_macho_image(_dyld_get_image_header(index), _dyld_get_image_name(index),
                         index == 0 ? KEEL_DEBUG_IMAGE_MAIN : 0);
    }
}
#elif defined(__linux__)
static elf_file_mapping_t elf_file_mapping(const ElfW(Phdr)* header) {
    return (elf_file_mapping_t){header->p_offset, header->p_vaddr,
                                header->p_filesz, header->p_memsz};
}

static bool publish_elf_image(const ElfW(Phdr)* phdr, size_t phnum, uintptr_t slide,
                              const char* name, bool main) {
    uint64_t low = UINT64_MAX;
    uint64_t high = 0;
    char build_id[KEEL_DEBUG_IMAGE_BUILD_ID_SIZE] = {0};
    for (size_t index = 0; index < phnum; ++index) {
        const ElfW(Phdr)* header = &phdr[index];
        if (header->p_type == PT_LOAD) {
            const uint64_t start = slide + header->p_vaddr;
            const uint64_t end = start + header->p_memsz;
            if (start < low) low = start;
            if (end > high) high = end;
        } else if (header->p_type == PT_NOTE) {
            const elf_file_mapping_t note_mapping = elf_file_mapping(header);
            const uint8_t* note = NULL;
            for (size_t load_index = 0; load_index < phnum; ++load_index) {
                const ElfW(Phdr)* segment = &phdr[load_index];
                if (segment->p_type != PT_LOAD) continue;
                const elf_file_mapping_t load = elf_file_mapping(segment);
                note = keel_debug_elf_note_data(slide, &note_mapping, &load,
                                                (segment->p_flags & PF_R) != 0);
                if (note) break;
            }
            if (note) keel_debug_elf_note_build_id(note, header->p_filesz, header->p_align, build_id);
        }
    }
    if (low == UINT64_MAX || high <= low) return false;
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    char path[PATH_MAX];
#else
    char path[KEEL_DEBUG_IMAGE_NAME_SIZE];
#endif
    if (main) {
        const ssize_t length = readlink("/proc/self/exe", path, sizeof(path) - 1);
        if (length > 0) {
            path[length] = '\0';
            name = path;
        } else {
            name = "<main>";
        }
    }
#if !defined(KEEL_WASM_MINIMAL) && !defined(KEEL_RT_COMPACT)
    name = discovery_image_name(name);
#endif
    return publish_image(name, low, high - low, slide, build_id,
                         main ? KEEL_DEBUG_IMAGE_MAIN : 0) != 0;
}

typedef struct {
    const ElfW(Phdr)* main_phdr;
    uint32_t count;
    bool main_registered;
} elf_discovery_t;

static int discover_phdr(struct dl_phdr_info* info, size_t info_size, void* data) {
    (void)info_size;
    elf_discovery_t* discovery = data;
    const bool main = !info->dlpi_name || !*info->dlpi_name;
    /* musl can report the executable with a nonempty name. Let the auxv
     * fallback register it once with the main-image flag. */
    if (!main && info->dlpi_phdr == discovery->main_phdr) return 0;
    const uint32_t limit = KEEL_DEBUG_DISCOVERY_IMAGES - (!main && !discovery->main_registered);
    if (discovery->count >= limit) return 1;
    if (publish_elf_image(info->dlpi_phdr, info->dlpi_phnum, info->dlpi_addr, info->dlpi_name, main)) {
        ++discovery->count;
        discovery->main_registered |= main;
    }
    return 0;
}

static void discover_images(void) {
    const uintptr_t phdr_addr = getauxval(AT_PHDR);
    const ElfW(Phdr)* phdr = (const ElfW(Phdr)*)phdr_addr;
    elf_discovery_t discovery = { .main_phdr = phdr };
    (void)dl_iterate_phdr(discover_phdr, &discovery);
    if (discovery.main_registered || !phdr || getauxval(AT_PHENT) != sizeof(*phdr)) return;

    const size_t phnum = getauxval(AT_PHNUM);
    if (phnum > (UINTPTR_MAX - phdr_addr) / sizeof(*phdr)) return;
    for (size_t index = 0; index < phnum; ++index) {
        if (phdr[index].p_type != PT_PHDR || phdr[index].p_vaddr > phdr_addr) continue;
        (void)publish_elf_image(phdr, phnum, phdr_addr - phdr[index].p_vaddr, NULL, true);
        return;
    }

    /* Without PT_PHDR, the table and the ELF header can have different
     * file-to-memory translations. Use the load that maps the whole table. */
    const ElfW(Ehdr)* ehdr = (const ElfW(Ehdr)*)__ehdr_start;
    for (size_t index = 0; index < phnum; ++index) {
        if (phdr[index].p_type != PT_LOAD) continue;
        const elf_file_mapping_t load = elf_file_mapping(&phdr[index]);
        uintptr_t slide;
        if (!keel_debug_elf_phdr_load_bias(phdr_addr, ehdr->e_phoff, phnum, sizeof(*phdr),
                                          &load, &slide))
            continue;
        (void)publish_elf_image(phdr, phnum, slide, NULL, true);
        return;
    }
}
#elif defined(_WIN32)
static INIT_ONCE image_discovery_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK discover_images(PINIT_ONCE once, PVOID arg, PVOID* context) {
    (void)once;
    (void)arg;
    (void)context;
    const HMODULE module = GetModuleHandleW(NULL);
    if (!module) return TRUE;
    const IMAGE_DOS_HEADER* dos = (const IMAGE_DOS_HEADER*)module;
    if (dos->e_magic != IMAGE_DOS_SIGNATURE || dos->e_lfanew <= 0) return TRUE;
    const IMAGE_NT_HEADERS* pe = (const IMAGE_NT_HEADERS*)((const uint8_t*)dos + dos->e_lfanew);
    if (pe->Signature != IMAGE_NT_SIGNATURE || !pe->OptionalHeader.SizeOfImage) return TRUE;

    char path[MAX_PATH];
    const DWORD length = GetModuleFileNameA(module, path, MAX_PATH);
    const char* name = "<main>";
    if (length > 0 && length < MAX_PATH) {
        name = path;
        if (length >= KEEL_DEBUG_IMAGE_NAME_SIZE) {
            const char* basename = strrchr(path, '\\');
            if (basename && basename[1]) name = basename + 1;
        }
    }
    (void)publish_image(name, (uintptr_t)module, pe->OptionalHeader.SizeOfImage, 0, NULL,
                        KEEL_DEBUG_IMAGE_MAIN);
    return TRUE;
}
#else
static void discover_images(void) {}
#endif

#if !defined(_WIN32)
static pthread_once_t image_discovery_once = PTHREAD_ONCE_INIT;
#endif

static void ensure_images_discovered(void) {
#if defined(_WIN32)
    (void)InitOnceExecuteOnce(&image_discovery_once, discover_images, NULL, NULL);
#else
    (void)pthread_once(&image_discovery_once, discover_images);
#endif
}

static size_t snapshot_published_images(keel_debug_image_record_t* out, size_t capacity) {
    const uint32_t available = published_image_count();
    if (!out) return available;
    const size_t limit = capacity < available ? capacity : available;
    size_t copied = 0;
    for (uint32_t index = 0; index < available; ++index) {
        keel_debug_image_record_t record;
        if (!copy_image_record(&record, &image_slots[index])) continue;
        if (copied < limit) out[copied] = record;
        ++copied;
    }
    return copied;
}

size_t keel_debug_snapshot_images(keel_debug_image_record_t* out, size_t capacity) {
    ensure_images_discovered();
    return snapshot_published_images(out, capacity);
}

#if (defined(__GNUC__) || defined(__clang__)) && !defined(_WIN32)
__attribute__((constructor)) static void keel_debug_discover_images_at_init(void) {
    ensure_images_discovered();
}
#endif

static uint64_t thread_id(void) {
#if defined(__APPLE__)
    uint64_t tid = 0;
    if (pthread_threadid_np(NULL, &tid) == 0) return tid;
#elif defined(__linux__)
    return (uint64_t)syscall(SYS_gettid);
#endif
#if !defined(__linux__)
    keel_os_thread_id_t native = keel_os_thread_id();
    uint64_t raw = 0;
    _Static_assert(sizeof(native) <= sizeof(raw), "unsupported thread ID width");
    memcpy(&raw, &native, sizeof(native));
    return raw;
#endif
}

static uint64_t executable_base(void) {
#if defined(__APPLE__)
    /* The runtime can also be embedded in a dylib, where the executable's
     * header symbol is unavailable. Discovery publishes the main image in
     * normal context before either crash track can run. */
    const uint32_t count = published_image_count();
    for (uint32_t i = 0; i < count; ++i) {
        keel_debug_image_record_t image;
        if (copy_image_record(&image, &image_slots[i]) && (image.flags & KEEL_DEBUG_IMAGE_MAIN))
            return image.base_addr;
    }
    return 0;
#elif defined(__linux__)
    return (uintptr_t)__ehdr_start;
#elif defined(_WIN32)
    extern IMAGE_DOS_HEADER __ImageBase;
    return (uintptr_t)&__ImageBase;
#else
    return 0;
#endif
}

#if defined(__GNUC__) && !defined(_WIN32)
typedef struct {
    uintptr_t previous;
    uintptr_t return_pc;
} debug_frame_t;

static bool in_stack(uintptr_t frame, uintptr_t low, uintptr_t high) {
    return frame >= low && frame <= high && high - frame >= sizeof(debug_frame_t) &&
           frame % _Alignof(debug_frame_t) == 0;
}

static uint64_t raw_pc(uintptr_t pc) {
#if defined(__arm64e__)
    return (uintptr_t)__builtin_ptrauth_strip((void*)pc, 0);
#else
    return pc;
#endif
}

static bool read_frame(debug_frame_t* out, uintptr_t frame, uintptr_t low, uintptr_t high) {
    if (high && !in_stack(frame, low, high)) return false;
#if defined(__linux__)
    if (!high) {
        /* Native Linux stack queries can allocate (especially for main).
         * A kernel copy stops at unreadable memory without faulting here. */
        struct iovec local = {out, sizeof(*out)};
        struct iovec remote = {(void*)frame, sizeof(*out)};
        return syscall(SYS_process_vm_readv, getpid(), &local, 1UL, &remote, 1UL, 0UL) ==
               (ssize_t)sizeof(*out);
    }
#else
    if (!high) return false;
#endif
    memcpy(out, (const void*)frame, sizeof(*out));
    return true;
}

static size_t walk_frames(uint64_t* pcs, size_t capacity, uintptr_t frame, uintptr_t low, uintptr_t high) {
    size_t count = 0;
    debug_frame_t record;
    if (!capacity || !read_frame(&record, frame, low, high)) return 0;
    while (count < capacity) {
        if (record.previous <= frame || record.previous - frame > KEEL_CORO_STACK_SIZE ||
            record.previous % _Alignof(debug_frame_t) != 0) break;
        frame = record.previous;
        if (!read_frame(&record, frame, low, high)) break;
        uint64_t pc = raw_pc(record.return_pc);
        if (!pc) break;
        pcs[count++] = pc;
    }
    return count;
}

static bool frame_stack_bounds(uintptr_t frame, uintptr_t* low, uintptr_t* high) {
    keel_machine_ctx_t stack;
    stack.stack_bytes = 0;
#if defined(__APPLE__)
    pthread_t self = pthread_self();
    *high = (uintptr_t)pthread_get_stackaddr_np(self);
    *low = *high - pthread_get_stacksize_np(self);
    /* The original pthread stack stays the same when a virtual stack runs.
     * Avoid even touching runtime TLS on a cold native thread. */
    if (!in_stack(frame, *low, *high)) keel_carrier_copy_stack_bounds(&stack);
#elif defined(__linux__)
    /* The statically linked Linux runtime has loader-initialized TLS. */
    keel_carrier_copy_stack_bounds(&stack);
#endif
    (void)frame;
    if (!stack.stack_bytes) return false;
    *low = (uintptr_t)stack.stack_bottom;
    *high = *low + stack.stack_bytes;
    return true;
}
#endif

#if !defined(KEEL_WASM_MINIMAL) && !defined(_WIN32)
size_t keel_debug_capture_pcs(uint64_t* pcs, size_t capacity) {
#if defined(__GNUC__)
    if (!pcs || !capacity) return 0;
    uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
    uintptr_t low = 0, high = 0;
    frame_stack_bounds(frame, &low, &high);
    uint64_t caller = raw_pc((uintptr_t)__builtin_return_address(0));
    size_t count = 0;
    if (caller) pcs[count++] = caller;
    return count + walk_frames(pcs + count, capacity - count, frame, low, high);
#else
    (void)pcs;
    (void)capacity;
    return 0;
#endif
}
#endif

void keel_debug_capture_packet(keel_crash_packet_t* out, const char* kind, const char* message) {
    if (!out) return;
    memset(out, 0, sizeof(*out));
    out->magic = KEEL_CRASH_PACKET_MAGIC;
    out->version = KEEL_CRASH_PACKET_VERSION;
    out->thread_id = thread_id();
    out->timestamp_ns = keel_monotonic_now_ns();
    out->module_base = executable_base();
    copy_text(out->kind, sizeof(out->kind), kind);
    copy_text(out->message, sizeof(out->message), message);

    bool runtime_bound = native_is_prepared();
#if defined(__GNUC__) && !defined(_WIN32)
    uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
    uintptr_t low = 0, high = 0;
    runtime_bound |= frame_stack_bounds(frame, &low, &high);
    uint64_t caller = raw_pc((uintptr_t)__builtin_return_address(0));
    if (caller) out->frames[out->frame_count++] = caller;
    out->frame_count += (uint32_t)walk_frames(out->frames + out->frame_count,
                                             KEEL_CRASH_MAX_FRAMES - out->frame_count, frame, low, high);
#elif defined(_WIN32)
    /* The bound-carrier probe writes its fields for Windows Fibers as well,
     * even though the runtime leaves their OS-managed stack bounds at zero. */
    keel_machine_ctx_t stack;
    stack.stack_bytes = SIZE_MAX;
    keel_carrier_copy_stack_bounds(&stack);
    runtime_bound |= stack.stack_bytes != SIZE_MAX;
#if defined(_MSC_VER)
    out->frames[out->frame_count++] = (uintptr_t)_ReturnAddress();
#elif defined(__GNUC__)
    out->frames[out->frame_count++] = (uintptr_t)__builtin_return_address(0);
#endif
#endif

    if (runtime_bound) {
        keel_current_carrier_t current = keel_current_carrier();
        const keel_context_frame_t* context = keel_current_frame();
        if (context->domain) out->domain_id = context->domain->domain_id;
        if (current.hooks->is_coro) out->carrier_kind = KEEL_CRASH_CARRIER_VTHREAD;
        if (keel_exec_legacy_coro(current.carrier)->fn) out->task_id = (uintptr_t)current.carrier;
    }
}

/* The image table is copied from published slots only. */
static void make_packet_v2(keel_crash_packet_v2_t* out, const keel_crash_packet_t* base) {
    memset(out, 0, sizeof(*out));
    out->magic = KEEL_CRASH_PACKET_MAGIC;
    out->version = KEEL_CRASH_PACKET_V2_VERSION;
    out->domain_id = base->domain_id;
    out->task_id = base->task_id;
    out->thread_id = base->thread_id;
    out->carrier_kind = base->carrier_kind;
    out->timestamp_ns = base->timestamp_ns;
    out->module_base = base->module_base;
    copy_text(out->kind, sizeof(out->kind), base->kind);
    copy_text(out->message, sizeof(out->message), base->message);

    out->image_count = (uint32_t)snapshot_published_images(out->images, KEEL_CRASH_MAX_IMAGES);

    out->frame_count = base->frame_count;
    for (uint32_t frame = 0; frame < out->frame_count; ++frame) {
        const uint64_t pc = base->frames[frame];
        out->frames[frame].pc = pc;
        for (uint32_t image = 0; image < out->image_count; ++image) {
            const keel_debug_image_record_t* record = &out->images[image];
            if (!record->size || pc < record->base_addr) continue;
            if (pc - record->base_addr >= record->size) continue;
            out->frames[frame].image_id = record->image_id;
            out->frames[frame].rel_addr = pc - record->base_addr;
            break;
        }
    }
}

void keel_debug_capture_packet_v2(keel_crash_packet_v2_t* out, const char* kind,
                                  const char* message) {
    if (!out) return;
    keel_crash_packet_t base;
    keel_debug_capture_packet(&base, kind, message);
    make_packet_v2(out, &base);
}

static bool valid_packet(const keel_crash_packet_t* packet) {
    return packet && packet->magic == KEEL_CRASH_PACKET_MAGIC &&
           packet->version == KEEL_CRASH_PACKET_VERSION &&
           packet->carrier_kind <= KEEL_CRASH_CARRIER_VTHREAD &&
           packet->frame_count <= KEEL_CRASH_MAX_FRAMES;
}

static void write_le(uint8_t** dest, uint64_t value, size_t bytes) {
    while (bytes--) {
        *(*dest)++ = (uint8_t)value;
        value >>= 8;
    }
}

static uint64_t read_le(const uint8_t** src, size_t bytes) {
    uint64_t value = 0;
    for (size_t i = 0; i < bytes; ++i) value |= (uint64_t)*(*src)++ << (8 * i);
    return value;
}

static bool valid_wire(const uint8_t* wire, size_t size, size_t expected) {
    if (!wire || size != expected) return false;
    const uint8_t* checksum = wire + size - 4;
    return read_le(&checksum, 4) == keel_crc32(wire, size - 4);
}

static void write_wire_text(uint8_t** dest, const char* src, size_t size) {
    copy_text((char*)*dest, size, src);
    *dest += size;
}

bool keel_debug_packet_encode(const keel_crash_packet_t* packet, uint8_t* wire, size_t size) {
    if (!valid_packet(packet) || !wire || size < KEEL_CRASH_PACKET_WIRE_SIZE) return false;
    memset(wire, 0, KEEL_CRASH_PACKET_WIRE_SIZE);
    uint8_t* cursor = wire;
    write_le(&cursor, packet->magic, 4);
    write_le(&cursor, packet->version, 4);
    write_le(&cursor, packet->domain_id, 8);
    write_le(&cursor, packet->task_id, 8);
    write_le(&cursor, packet->thread_id, 8);
    write_le(&cursor, packet->carrier_kind, 4);
    write_le(&cursor, packet->frame_count, 4);
    write_le(&cursor, packet->timestamp_ns, 8);
    write_wire_text(&cursor, packet->kind, sizeof(packet->kind));
    write_wire_text(&cursor, packet->message, sizeof(packet->message));
    for (size_t i = 0; i < packet->frame_count; ++i) write_le(&cursor, packet->frames[i], 8);
    cursor += (KEEL_CRASH_MAX_FRAMES - packet->frame_count) * 8;
    write_le(&cursor, packet->module_base, 8);
    write_le(&cursor, keel_crc32(wire, (size_t)(cursor - wire)), 4);
    return true;
}

bool keel_debug_packet_decode(keel_crash_packet_t* out, const uint8_t* wire, size_t size) {
    if (!out || !valid_wire(wire, size, KEEL_CRASH_PACKET_WIRE_SIZE)) return false;
    const uint8_t* cursor = wire;
    keel_crash_packet_t packet = {0};
    packet.magic = (uint32_t)read_le(&cursor, 4);
    packet.version = (uint32_t)read_le(&cursor, 4);
    packet.domain_id = read_le(&cursor, 8);
    packet.task_id = read_le(&cursor, 8);
    packet.thread_id = read_le(&cursor, 8);
    packet.carrier_kind = (uint32_t)read_le(&cursor, 4);
    packet.frame_count = (uint32_t)read_le(&cursor, 4);
    if (!valid_packet(&packet)) return false;
    packet.timestamp_ns = read_le(&cursor, 8);
    copy_text(packet.kind, sizeof(packet.kind), (const char*)cursor);
    cursor += sizeof(packet.kind);
    copy_text(packet.message, sizeof(packet.message), (const char*)cursor);
    cursor += sizeof(packet.message);
    for (size_t i = 0; i < packet.frame_count; ++i) packet.frames[i] = read_le(&cursor, 8);
    cursor += (KEEL_CRASH_MAX_FRAMES - packet.frame_count) * 8;
    packet.module_base = read_le(&cursor, 8);
    *out = packet;
    return true;
}

static bool valid_packet_v2(const keel_crash_packet_v2_t* packet) {
    return packet && packet->magic == KEEL_CRASH_PACKET_MAGIC &&
           packet->version == KEEL_CRASH_PACKET_V2_VERSION &&
           packet->carrier_kind <= KEEL_CRASH_CARRIER_VTHREAD &&
           packet->frame_count <= KEEL_CRASH_MAX_FRAMES &&
           packet->image_count <= KEEL_CRASH_MAX_IMAGES;
}

static void read_wire_text(const uint8_t** src, char* dst, size_t size) {
    memcpy(dst, *src, size);
    dst[size - 1] = '\0';
    *src += size;
}

static uint8_t* encode_v2_payload(const keel_crash_packet_v2_t* packet, uint8_t* wire,
                                  uint32_t magic, uint32_t version) {
    uint8_t* cursor = wire;
    write_le(&cursor, magic, 4);
    write_le(&cursor, version, 4);
    write_le(&cursor, packet->domain_id, 8);
    write_le(&cursor, packet->task_id, 8);
    write_le(&cursor, packet->thread_id, 8);
    write_le(&cursor, packet->carrier_kind, 4);
    write_le(&cursor, packet->frame_count, 4);
    write_le(&cursor, packet->timestamp_ns, 8);
    write_wire_text(&cursor, packet->kind, sizeof(packet->kind));
    write_wire_text(&cursor, packet->message, sizeof(packet->message));
    write_le(&cursor, packet->image_count, 4);
    write_le(&cursor, packet->reserved, 4);
    /* The caller zeroes the wire buffer, including unused table entries. */
    for (size_t index = 0; index < packet->image_count; ++index) {
        const keel_debug_image_record_t* image = &packet->images[index];
        write_le(&cursor, image->image_id, 4);
        write_le(&cursor, image->flags, 4);
        write_le(&cursor, image->base_addr, 8);
        write_le(&cursor, image->size, 8);
        write_le(&cursor, image->slide, 8);
        write_wire_text(&cursor, image->name, sizeof(image->name));
        write_wire_text(&cursor, image->build_id, sizeof(image->build_id));
    }
    cursor += (KEEL_CRASH_MAX_IMAGES - packet->image_count) * sizeof(packet->images[0]);
    for (size_t index = 0; index < packet->frame_count; ++index) {
        const keel_crash_frame_v2_t* frame = &packet->frames[index];
        write_le(&cursor, frame->pc, 8);
        write_le(&cursor, frame->rel_addr, 8);
        write_le(&cursor, frame->image_id, 4);
        write_le(&cursor, frame->reserved, 4);
    }
    cursor += (KEEL_CRASH_MAX_FRAMES - packet->frame_count) * sizeof(packet->frames[0]);
    write_le(&cursor, packet->module_base, 8);
    return cursor;
}

bool keel_debug_packet_v2_encode(const keel_crash_packet_v2_t* packet, uint8_t* wire, size_t size) {
    if (!valid_packet_v2(packet) || !wire || size < KEEL_CRASH_PACKET_V2_WIRE_SIZE) return false;
    memset(wire, 0, KEEL_CRASH_PACKET_V2_WIRE_SIZE);
    uint8_t* cursor = encode_v2_payload(packet, wire, packet->magic, packet->version);
    write_le(&cursor, keel_crc32(wire, (size_t)(cursor - wire)), 4);
    return true;
}

static const uint8_t* decode_v2_payload(keel_crash_packet_v2_t* out, const uint8_t* wire,
                                        uint32_t magic, uint32_t version) {
    const uint8_t* cursor = wire;
    keel_crash_packet_v2_t packet;
    memset(&packet, 0, sizeof(packet));
    if (read_le(&cursor, 4) != magic || read_le(&cursor, 4) != version) return NULL;
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    packet.domain_id = read_le(&cursor, 8);
    packet.task_id = read_le(&cursor, 8);
    packet.thread_id = read_le(&cursor, 8);
    packet.carrier_kind = (uint32_t)read_le(&cursor, 4);
    packet.frame_count = (uint32_t)read_le(&cursor, 4);
    packet.timestamp_ns = read_le(&cursor, 8);
    read_wire_text(&cursor, packet.kind, sizeof(packet.kind));
    read_wire_text(&cursor, packet.message, sizeof(packet.message));
    packet.image_count = (uint32_t)read_le(&cursor, 4);
    packet.reserved = (uint32_t)read_le(&cursor, 4);
    if (!valid_packet_v2(&packet)) return NULL;
    for (size_t index = 0; index < packet.image_count; ++index) {
        keel_debug_image_record_t* image = &packet.images[index];
        image->image_id = (uint32_t)read_le(&cursor, 4);
        image->flags = (uint32_t)read_le(&cursor, 4);
        image->base_addr = read_le(&cursor, 8);
        image->size = read_le(&cursor, 8);
        image->slide = read_le(&cursor, 8);
        read_wire_text(&cursor, image->name, sizeof(image->name));
        read_wire_text(&cursor, image->build_id, sizeof(image->build_id));
    }
    cursor += (KEEL_CRASH_MAX_IMAGES - packet.image_count) * sizeof(packet.images[0]);
    for (size_t index = 0; index < packet.frame_count; ++index) {
        keel_crash_frame_v2_t* frame = &packet.frames[index];
        frame->pc = read_le(&cursor, 8);
        frame->rel_addr = read_le(&cursor, 8);
        frame->image_id = (uint32_t)read_le(&cursor, 4);
        frame->reserved = (uint32_t)read_le(&cursor, 4);
    }
    cursor += (KEEL_CRASH_MAX_FRAMES - packet.frame_count) * sizeof(packet.frames[0]);
    packet.module_base = read_le(&cursor, 8);
    *out = packet;
    return cursor;
}

bool keel_debug_packet_v2_decode(keel_crash_packet_v2_t* out, const uint8_t* wire, size_t size) {
    if (!out || !valid_wire(wire, size, KEEL_CRASH_PACKET_V2_WIRE_SIZE)) return false;
    return decode_v2_payload(out, wire, KEEL_CRASH_PACKET_MAGIC, KEEL_CRASH_PACKET_V2_VERSION)
           != NULL;
}

#if !defined(KEEL_WASM_MINIMAL)
bool keel_debug_fatal_trap_packet_encode(const keel_fatal_trap_packet_v1_t* packet,
                                        uint8_t* wire, size_t size) {
    if (!packet || !valid_packet_v2(&packet->crash) || !wire ||
        size < KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE) return false;
    memset(wire, 0, KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE);
    uint8_t* cursor = encode_v2_payload(&packet->crash, wire, KEEL_FATAL_TRAP_MAGIC,
                                        KEEL_FATAL_TRAP_VERSION);
    const keel_fatal_trap_summary_t* summary = &packet->summary;
    write_le(&cursor, summary->trap_kind, 4);
    write_le(&cursor, summary->holding_shared_lock, 4);
    write_le(&cursor, summary->cleanup_depth, 4);
    write_le(&cursor, summary->cleanup_top_kind, 4);
    write_le(&cursor, summary->async_site_id, 8);
    write_le(&cursor, summary->flight_seq, 8);
    write_le(&cursor, keel_crc32(wire, (size_t)(cursor - wire)), 4);
    return true;
}

bool keel_debug_fatal_trap_packet_decode(keel_fatal_trap_packet_v1_t* out,
                                        const uint8_t* wire, size_t size) {
    if (!out || !valid_wire(wire, size, KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE)) return false;
    keel_fatal_trap_packet_v1_t packet;
    const uint8_t* cursor = decode_v2_payload(&packet.crash, wire, KEEL_FATAL_TRAP_MAGIC,
                                               KEEL_FATAL_TRAP_VERSION);
    if (!cursor) return false;
    keel_fatal_trap_summary_t* summary = &packet.summary;
    summary->trap_kind = (uint32_t)read_le(&cursor, 4);
    summary->holding_shared_lock = (uint32_t)read_le(&cursor, 4);
    summary->cleanup_depth = (uint32_t)read_le(&cursor, 4);
    summary->cleanup_top_kind = (uint32_t)read_le(&cursor, 4);
    summary->async_site_id = read_le(&cursor, 8);
    summary->flight_seq = read_le(&cursor, 8);
    if (summary->holding_shared_lock > 1 ||
        summary->cleanup_depth > KEEL_FATAL_TRAP_MAX_CLEANUP_DEPTH) return false;
    *out = packet;
    return true;
}

_Static_assert(KEEL_ATOMIC_ALWAYS_LOCK_FREE(int, ATOMIC_INT_LOCK_FREE),
               "signal capture requires lock-free integer atomics");
#if defined(_WIN32)
static atomic_int crash_fd = -1;
#endif
enum { CRASH_IDLE = 0, CRASH_WRITING = 1, CRASH_DONE = 2 };
static atomic_int crash_state = CRASH_IDLE;
/* Setup is serialized on the normal execution path only. */
static atomic_flag crash_setup = ATOMIC_FLAG_INIT;

static bool claim_crash_packet(void) {
    int expected = CRASH_IDLE;
    return atomic_compare_exchange_strong_explicit(&crash_state, &expected, CRASH_WRITING,
                                                    memory_order_acq_rel, memory_order_acquire);
}

static void finish_crash_packet(void) {
    atomic_store_explicit(&crash_state, CRASH_DONE, memory_order_release);
}

void keel_debug_wait_crash_packet(void) {
    /* A reentrant fault or a stuck write must still terminate the process. */
    for (unsigned i = 0; i < 500; ++i) {
        if (atomic_load_explicit(&crash_state, memory_order_acquire) != CRASH_WRITING) return;
#if defined(_WIN32)
        Sleep(1);
#else
        (void)nanosleep(&(struct timespec){.tv_nsec = 1000000}, NULL);
#endif
    }
}

static void close_crash_file(int fd) {
#if defined(_WIN32)
    (void)_close(fd);
#else
    (void)close(fd);
#endif
}

static int open_crash_file(const char* path) {
    if (!path || !*path) return -1;
#if defined(_WIN32)
    return _open(path, _O_WRONLY | _O_CREAT | _O_TRUNC | _O_BINARY | _O_NOINHERIT,
                 _S_IREAD | _S_IWRITE);
#else
    int fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC | O_NONBLOCK, 0600);
    if (fd < 0) return -1;
    struct stat info;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && ftruncate(fd, 0) == 0) return fd;
    close_crash_file(fd);
    return -1;
#endif
}

static void write_crash_file(int fd, const uint8_t* data, size_t size) {
    while (size) {
#if defined(_WIN32)
        int written = _write(fd, data, (unsigned int)size);
#else
        ssize_t written = write(fd, data, size);
        if (written < 0 && errno == EINTR) continue;
#endif
        if (written <= 0) return;
        data += written;
        size -= (size_t)written;
    }
}

#if !defined(_WIN32)
enum { CRASH_ALT_STACK_SIZE = 64 * 1024 };
static pthread_once_t crash_altstack_once = PTHREAD_ONCE_INIT;
static pthread_key_t crash_altstack_key;
static bool crash_altstack_key_ready;

static void release_crash_altstack(void* mem) {
    stack_t current;
    if (sigaltstack(NULL, &current) != 0) return;
    if (!(current.ss_flags & SS_DISABLE) && current.ss_sp == mem) {
        stack_t disabled = {.ss_flags = SS_DISABLE};
        if (sigaltstack(&disabled, NULL) != 0) return;
    }
    (void)munmap(mem, CRASH_ALT_STACK_SIZE);
}

static void create_crash_altstack_key(void) {
    crash_altstack_key_ready = pthread_key_create(&crash_altstack_key, release_crash_altstack) == 0;
}

static bool prepare_crash_altstack(void) {
    stack_t current;
    if (sigaltstack(NULL, &current) != 0) return false;
    if (!(current.ss_flags & SS_DISABLE) && current.ss_size >= CRASH_ALT_STACK_SIZE) return true;
    if (pthread_once(&crash_altstack_once, create_crash_altstack_key) || !crash_altstack_key_ready)
        return false;
    void* mem = pthread_getspecific(crash_altstack_key);
    const bool fresh = mem == NULL;
    if (fresh) {
        mem = mmap(NULL, CRASH_ALT_STACK_SIZE, PROT_READ | PROT_WRITE,
                   MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mem == MAP_FAILED) return false;
        if (pthread_setspecific(crash_altstack_key, mem) != 0) {
            (void)munmap(mem, CRASH_ALT_STACK_SIZE);
            return false;
        }
    }
    stack_t stack = {.ss_sp = mem, .ss_size = CRASH_ALT_STACK_SIZE};
    /* On failure the thread key still owns the mapping and a retry can reuse it. */
    return sigaltstack(&stack, NULL) == 0;
}

static uintptr_t interrupted_pc(const ucontext_t* context) {
#if defined(__APPLE__) && defined(__aarch64__)
    return (uintptr_t)__darwin_arm_thread_state64_get_pc(context->uc_mcontext->__ss);
#elif defined(__APPLE__) && defined(__x86_64__)
    return (uintptr_t)context->uc_mcontext->__ss.__rip;
#elif defined(__linux__) && defined(__aarch64__)
    return (uintptr_t)context->uc_mcontext.pc;
#elif defined(__linux__) && defined(__x86_64__)
    return (uintptr_t)context->uc_mcontext.gregs[REG_RIP];
#else
    (void)context;
    return 0;
#endif
}

static void capture_signal(int sig, siginfo_t* info, void* context) {
    (void)info;
#if defined(__linux__)
    if (sig == SIGABRT && keel_obs_record_process_fatal)
        keel_obs_record_process_fatal(KEEL_OBS_TRAP_SIGABRT, 0);
#endif
    int fd = atomic_load_explicit(&crash_fd, memory_order_acquire);
    if (fd >= 0 && claim_crash_packet()) {
        keel_crash_packet_t base = {0};
        base.module_base = executable_base();
        struct timespec time;
        if (clock_gettime(CLOCK_MONOTONIC, &time) == 0)
            base.timestamp_ns = (uint64_t)time.tv_sec * UINT64_C(1000000000) + (uint64_t)time.tv_nsec;
        /* Only trust the kernel-supplied register state. The interrupted
         * stack, carrier, async frame and cleanup chain may all be corrupt. */
        uintptr_t pc = interrupted_pc(context);
        if (pc) base.frames[base.frame_count++] = pc;
        const char* kind = sig == SIGSEGV ? "SIGSEGV" : sig == SIGBUS ? "SIGBUS" :
                           sig == SIGILL ? "SIGILL" : "SIGABRT";
        copy_text(base.kind, sizeof(base.kind), kind);
        keel_crash_packet_v2_t packet;
        uint8_t wire[KEEL_CRASH_PACKET_V2_WIRE_SIZE];
        make_packet_v2(&packet, &base);
        if (keel_debug_packet_v2_encode(&packet, wire, sizeof(wire)))
            write_crash_file(fd, wire, sizeof(wire));
        finish_crash_packet();
    } else {
        keel_debug_wait_crash_packet();
    }

    struct sigaction action = {.sa_handler = SIG_DFL};
    sigemptyset(&action.sa_mask);
    /* The signal stays blocked until sigreturn, which delivers the re-raise
     * to this thread with its default disposition (including core dumps). */
    if (sigaction(sig, &action, NULL) != 0 || raise(sig) != 0) _Exit(128 + sig);
}

static bool install_signal_actions(void) {
    static bool installed;
    if (installed) return true;
    const int signals[] = {SIGSEGV, SIGBUS, SIGILL, SIGABRT};
    struct sigaction old[sizeof(signals) / sizeof(signals[0])];
    struct sigaction action = {.sa_sigaction = capture_signal, .sa_flags = SA_SIGINFO | SA_ONSTACK};
    sigfillset(&action.sa_mask);
    for (size_t i = 0; i < sizeof(signals) / sizeof(signals[0]); ++i) {
        if (sigaction(signals[i], &action, &old[i]) != 0) {
            while (i) {
                --i;
                (void)sigaction(signals[i], &old[i], NULL);
            }
            return false;
        }
    }
    installed = true;
    return true;
}
#endif

bool keel_debug_install_crash_handlers(const char* out_path) {
    if (!out_path) out_path = getenv("KEEL_CRASH_OUT");
    if ((!out_path || !*out_path) && atomic_load_explicit(&crash_fd, memory_order_acquire) < 0)
        return false;
#if !defined(_WIN32)
    if (!prepare_crash_altstack()) return false;
#endif
    ensure_images_discovered();
    while (atomic_flag_test_and_set_explicit(&crash_setup, memory_order_acquire)) {}
    int fd = atomic_load_explicit(&crash_fd, memory_order_relaxed);
    if (fd < 0) {
        fd = open_crash_file(out_path);
        if (fd >= 0) atomic_store_explicit(&crash_fd, fd, memory_order_release);
    }
    bool ready = fd >= 0;
#if !defined(_WIN32)
    ready = ready && install_signal_actions();
#endif
    atomic_flag_clear_explicit(&crash_setup, memory_order_release);
    return ready;
}

bool keel_debug_crash_output_requested(void) {
    if (atomic_load_explicit(&crash_fd, memory_order_acquire) >= 0) return true;
    const char* path = getenv("KEEL_CRASH_OUT");
    return path && *path;
}

void keel_debug_dump_fatal_trap(const keel_fatal_packet_t* fatal,
                               const keel_fatal_trap_summary_t* summary) {
    int fd = atomic_load_explicit(&crash_fd, memory_order_acquire);
    const char* path = fd < 0 ? getenv("KEEL_CRASH_OUT") : NULL;
    if ((fd < 0 && (!path || !*path)) || !claim_crash_packet()) {
        keel_debug_wait_crash_packet();
        return;
    }
    const bool local = fd < 0;
    if (local) {
        fd = open_crash_file(path);
        if (fd < 0) {
            finish_crash_packet();
            return;
        }
    }

    keel_crash_packet_t base = {0};
    if (fatal->pc_count == 0) {
        keel_debug_capture_packet(&base, fatal->kind, fatal->message);
    } else {
        base.module_base = executable_base();
        base.frame_count = fatal->pc_count;
        for (uint32_t i = 0; i < fatal->pc_count; ++i) base.frames[i] = fatal->pcs[i];
        copy_text(base.kind, sizeof(base.kind), fatal->kind);
        copy_text(base.message, sizeof(base.message), fatal->message);
    }
    base.domain_id = fatal->domain_id;
    base.task_id = fatal->task_id;
    base.thread_id = fatal->thread_id;
    base.timestamp_ns = fatal->timestamp_ns;
    keel_fatal_trap_packet_v1_t packet;
    make_packet_v2(&packet.crash, &base);
    packet.summary = *summary;
    uint8_t wire[KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE];
    if (keel_debug_fatal_trap_packet_encode(&packet, wire, sizeof(wire)))
        write_crash_file(fd, wire, sizeof(wire));
    if (local) close_crash_file(fd);
    finish_crash_packet();
}
#endif

static const char* module_name(const char* path) {
    if (!path || !*path) return "<unknown>";
    const char* name = strrchr(path, '/');
#if defined(_WIN32)
    const char* backslash = strrchr(path, '\\');
    if (backslash && (!name || backslash > name)) name = backslash;
#endif
    return name ? name + 1 : path;
}

#if !defined(_WIN32)
static bool start_symbolizer(char* const argv[], const int fds[2], pid_t* pid) {
    posix_spawn_file_actions_t actions;
    if (posix_spawn_file_actions_init(&actions)) return false;
    int err = posix_spawn_file_actions_addclose(&actions, fds[0]);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, fds[1], STDOUT_FILENO);
    if (!err && fds[1] != STDOUT_FILENO) err = posix_spawn_file_actions_addclose(&actions, fds[1]);
    if (!err) err = posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    if (!err) err = posix_spawnp(pid, argv[0], &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    return err == 0;
}

static bool read_symbolizer(char* const argv[], char* result, size_t size) {
    int fds[2];
    if (pipe(fds)) return false;

    pid_t pid;
    bool started = fcntl(fds[0], F_SETFD, FD_CLOEXEC) == 0 &&
                   fcntl(fds[1], F_SETFD, FD_CLOEXEC) == 0 &&
                   start_symbolizer(argv, fds, &pid);
    close(fds[1]);
    if (!started) {
        close(fds[0]);
        return false;
    }

    size_t used = 0;
    char chunk[256];
    ssize_t n;
    do {
        n = read(fds[0], chunk, sizeof(chunk));
        if (n > 0) {
            size_t space = size - 1 - used;
            size_t copied = (size_t)n < space ? (size_t)n : space;
            memcpy(result + used, chunk, copied);
            used += copied;
        }
    } while (n > 0 || (n < 0 && errno == EINTR));
    close(fds[0]);

    int status;
    pid_t waited;
    do {
        waited = waitpid(pid, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (n < 0 || waited != pid || !WIFEXITED(status) || WEXITSTATUS(status) != 0) return false;

    while (used && (result[used - 1] == '\n' || result[used - 1] == '\r')) --used;
    result[used] = '\0';
    return used && strncmp(result, "??", 2) != 0 && strncmp(result, "0x", 2) != 0;
}

static bool offline_symbol(const char* path, uint64_t base, uint64_t pc, char* out, size_t size) {
    /* Return addresses refer to the instruction after the call. Resolve a
     * byte inside the call so DWARF can report the call site. */
    uint64_t address = pc > base ? pc - 1 : pc;
    char addr[2 + 16 + 1];
#if defined(__APPLE__)
#if defined(__aarch64__)
    char arch[] = "arm64";
#else
    char arch[] = "x86_64";
#endif
    char load[sizeof(addr)];
    snprintf(load, sizeof(load), "0x%" PRIx64, base);
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address);
    char* argv[] = {"atos", "-arch", arch, "-o", (char*)path, "-l", load, addr, NULL};
#else
    snprintf(addr, sizeof(addr), "0x%" PRIx64, address - base);
    char* argv[] = {"llvm-symbolizer", "--relative-address", "--no-inlines", "--pretty-print",
                    "--obj", (char*)path, addr, NULL};
#endif
    return read_symbolizer(argv, out, size);
}
#endif

size_t keel_debug_symbolize_frame(const keel_crash_packet_t* packet, size_t frame_index,
                                  const keel_debug_image_t* image, char* out, size_t size) {
    if (size && !out) return 0;
    if (size) out[0] = '\0';
    if (!valid_packet(packet) || frame_index >= packet->frame_count) return 0;

    uint64_t pc = packet->frames[frame_index];
    uint64_t offset = pc;
    const char* module = "<unknown>";
    const char* symbol = NULL;
#if !defined(_WIN32)
    char offline[512];
#endif
#if defined(__linux__)
    keel_debug_image_record_t loaded;
#endif
    if (image && pc >= packet->module_base && pc - packet->module_base < image->mapped_size) {
        module = module_name(image->path);
        offset = pc - packet->module_base;
#if !defined(_WIN32)
        if (image->path && *image->path &&
            offline_symbol(image->path, packet->module_base, pc, offline, sizeof(offline))) {
            symbol = offline;
        }
#endif
    }
#if !defined(_WIN32)
    if (!image && pc && pc <= UINTPTR_MAX) {
        Dl_info info;
        if (dladdr((const void*)(uintptr_t)(pc - 1), &info)) {
            module = module_name(info.dli_fname);
            offset = pc - (uintptr_t)info.dli_fbase;
            symbol = info.dli_sname;
#if defined(__linux__)
        } else {
            const uint64_t address = pc - 1;
            ensure_images_discovered();
            const uint32_t count = published_image_count();
            for (uint32_t index = 0; index < count; ++index) {
                if (!copy_image_record(&loaded, &image_slots[index])) continue;
                if (address < loaded.base_addr || address - loaded.base_addr >= loaded.size) continue;
                module = module_name(loaded.name);
                offset = pc - loaded.base_addr;
                break;
            }
#endif
        }
    }
#endif
    int count = symbol ? snprintf(out, size, "%s (%s+0x%" PRIx64 ")", symbol, module, offset)
                       : snprintf(out, size, "%s+0x%" PRIx64, module, offset);
    return count > 0 ? (size_t)count : 0;
}

static void append(char* out, size_t size, size_t* used, const char* format, ...) {
    size_t remaining = *used < size ? size - *used : 0;
    va_list args;
    va_start(args, format);
    int count = vsnprintf(remaining ? out + *used : NULL, remaining, format, args);
    va_end(args);
    if (count > 0) *used += (size_t)count;
}

size_t keel_debug_format_packet(const keel_crash_packet_t* packet, const keel_debug_image_t* image,
                                char* out, size_t size) {
    if (size && !out) return 0;
    if (size) out[0] = '\0';
    if (!valid_packet(packet)) return 0;

    size_t used = 0;
    append(out, size, &used,
           "%.64s: %.256s\ncarrier=%s domain=%" PRIu64 " task=%" PRIu64
           " thread=%" PRIu64 " timestamp_ns=%" PRIu64 "\n",
           packet->kind, packet->message,
           packet->carrier_kind == KEEL_CRASH_CARRIER_VTHREAD ? "vthread" : "os",
           packet->domain_id, packet->task_id, packet->thread_id, packet->timestamp_ns);
    for (size_t i = 0; i < packet->frame_count; ++i) {
        char symbol[768];
        keel_debug_symbolize_frame(packet, i, image, symbol, sizeof(symbol));
        append(out, size, &used, "#%zu 0x%" PRIx64 " %s\n", i, packet->frames[i], symbol);
    }
    return used;
}

size_t keel_debug_format_packet_v2(const keel_crash_packet_v2_t* packet, char* out, size_t size) {
    if (size && !out) return 0;
    if (size) out[0] = '\0';
    if (!valid_packet_v2(packet)) return 0;

    size_t used = 0;
    append(out, size, &used,
           "%.64s: %.256s\ncarrier=%s domain=%" PRIu64 " task=%" PRIu64
           " thread=%" PRIu64 " timestamp_ns=%" PRIu64 " images=%u\n",
           packet->kind, packet->message,
           packet->carrier_kind == KEEL_CRASH_CARRIER_VTHREAD ? "vthread" : "os",
           packet->domain_id, packet->task_id, packet->thread_id, packet->timestamp_ns,
           packet->image_count);
    for (uint32_t index = 0; index < packet->image_count; ++index) {
        const keel_debug_image_record_t* image = &packet->images[index];
        append(out, size, &used,
               "image[%u] name=%s base=0x%" PRIx64 " size=0x%" PRIx64 " slide=0x%" PRIx64
               " build_id=%s%s\n",
               image->image_id, image->name, image->base_addr, image->size, image->slide,
               image->build_id, (image->flags & KEEL_DEBUG_IMAGE_MAIN) ? " main" : "");
    }
    for (uint32_t frame = 0; frame < packet->frame_count; ++frame) {
        const keel_crash_frame_v2_t* record = &packet->frames[frame];
        const keel_debug_image_record_t* image = NULL;
        for (uint32_t index = 0; index < packet->image_count; ++index) {
            if (packet->images[index].image_id == record->image_id) {
                image = &packet->images[index];
                break;
            }
        }
        if (image) {
            append(out, size, &used,
                   "#%u pc=0x%" PRIx64 " %s+0x%" PRIx64 " rel=0x%" PRIx64 " image=%u\n", frame,
                   record->pc, module_name(image->name), record->rel_addr, record->rel_addr,
                   record->image_id);
        } else {
            append(out, size, &used, "#%u pc=0x%" PRIx64 " <unknown>+0x%" PRIx64 "\n", frame,
                   record->pc, record->pc);
        }
    }
    return used;
}

/* KOV-1316: 16-byte BuildProfile associated with an offline SiteID table. */
typedef struct keel_build_profile_16b {
    uint8_t version;          /* 1 or 2 */
    uint8_t opt_level;        /* v2: app in the low nibble, runtime in the high nibble */
    uint8_t lto_mode;         /* 0=none, 1=thin, 2=full */
    uint8_t sanitizer_mask;   /* bit0=asan, bit1=ubsan, bit2=tsan, bit3=msan */
    uint32_t build_id_fold32; /* FNV-1a fold of ELF NT_GNU_BUILD_ID / Mach-O LC_UUID */
    uint64_t site_table_hash; /* 64-bit digest of offline SiteID manifest */
} keel_build_profile_16b_t;

_Static_assert(sizeof(keel_build_profile_16b_t) == 16, "BuildProfile must be exactly 16 bytes");

static uint32_t keel_fnv1a_32_bytes(const uint8_t* data, size_t len) {
    uint32_t h = 2166136261u;
    for (size_t i = 0; i < len; ++i) {
        h ^= (uint32_t)data[i];
        h *= 16777619u;
    }
    return h;
}

void keel_debug_build_profile_fingerprint(uint8_t opt_level, uint8_t lto_mode,
                                          uint8_t sanitizer_mask, const char* build_id_hex,
                                          uint64_t site_table_hash,
                                          keel_build_profile_16b_t* out_profile) {
    if (!out_profile) return;
    out_profile->version = 1u;
    out_profile->opt_level = opt_level;
    out_profile->lto_mode = lto_mode;
    out_profile->sanitizer_mask = sanitizer_mask;
    size_t id_len = build_id_hex ? strlen(build_id_hex) : 0u;
    out_profile->build_id_fold32 =
        id_len > 0 ? keel_fnv1a_32_bytes((const uint8_t*)build_id_hex, id_len) : 0u;
    out_profile->site_table_hash = site_table_hash;
}

bool keel_debug_build_profile_fingerprint_v2(uint8_t app_opt_level, uint8_t runtime_opt_level,
                                             uint8_t lto_mode, uint8_t sanitizer_mask,
                                             const char* build_id_hex, uint64_t site_table_hash,
                                             keel_build_profile_16b_t* out_profile) {
    if (!out_profile || app_opt_level > 5u || runtime_opt_level > 5u || lto_mode > 2u ||
        (sanitizer_mask & 0xf0u) != 0u) return false;
    uint8_t levels = (uint8_t)(app_opt_level | (runtime_opt_level << 4));
    keel_debug_build_profile_fingerprint(levels, lto_mode, sanitizer_mask, build_id_hex,
                                         site_table_hash, out_profile);
    out_profile->version = 2u;
    return true;
}

/* ClockCap / RngCap & @invariant (KOV-1316-ext / KOV-1323-ext / KOV-1325-ext):
 * Zero-cost `@repr(.transparent)` capability hooks into `keel_sim_chaos_t` + SHM `FatalPacketV1`. */
uint64_t keel_sim_cap_clock_now_ns(uint64_t chaos_handle) {
    if (chaos_handle == 0u) {
        return keel_monotonic_now_ns();
    }
    keel_sim_chaos_t* chaos = (keel_sim_chaos_t*)(uintptr_t)chaos_handle;
    chaos->dispatches += 1u;
    uint64_t virtual_ns = 1000000000ULL + chaos->dispatches * 1000ULL;
    keel_sim_chaos_trace(chaos, 0xC10CULL, chaos->dispatches, virtual_ns);
    return virtual_ns;
}

uint64_t keel_sim_cap_rng_next_u64(uint64_t chaos_handle) {
    if (chaos_handle == 0u) {
        uint64_t t = keel_monotonic_now_ns();
        t ^= t >> 30;
        t *= 0xbf58476d1ce4e5b9ULL;
        t ^= t >> 27;
        t *= 0x94d049bb133111ebULL;
        return t ^ (t >> 31);
    }
    keel_sim_chaos_t* chaos = (keel_sim_chaos_t*)(uintptr_t)chaos_handle;
    uint64_t z = (chaos->rng_state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    uint64_t val = z ^ (z >> 31);
    keel_sim_chaos_trace(chaos, 0x524E47ULL, chaos->dispatches, val);
    return val;
}

#if defined(__GNUC__) || defined(__clang__)
__attribute__((cold, noinline))
#elif defined(_MSC_VER)
__declspec(noinline)
#endif
void keel_sim_cap_invariant_fatal(uint32_t site_id, uint32_t build_id_fold32,
                                  uint64_t chaos_seed, uint64_t transcript_hash,
                                  uint64_t lhs_val, uint64_t rhs_val) {
#if defined(__linux__)
    if (keel_obs_record_global_invariant_fatal) {
        keel_obs_record_global_invariant_fatal(site_id, build_id_fold32, chaos_seed,
                                              transcript_hash, lhs_val, rhs_val);
    }
#else
    (void)site_id;
    (void)build_id_fold32;
    (void)chaos_seed;
    (void)transcript_hash;
    (void)lhs_val;
    (void)rhs_val;
#endif
}
