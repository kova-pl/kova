#ifndef KEEL_LLVM_BRIDGE_H
#define KEEL_LLVM_BRIDGE_H

#include <stddef.h>
#include <stdint.h>

#ifdef KEEL_LLVM_BRIDGE_USE_STUBS
#include <string.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define KEEL_LLVM_BRIDGE_ABI_VERSION 1

typedef struct keel_llvm_bridge_cgu keel_llvm_bridge_cgu;

typedef int32_t keel_llvm_bridge_status;
enum {
    KEEL_LLVM_BRIDGE_OK = 0,
    KEEL_LLVM_BRIDGE_INVALID_ARGUMENT = 1,
    KEEL_LLVM_BRIDGE_INVALID_STATE = 2,
    KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET = 3,
    KEEL_LLVM_BRIDGE_INVALID_IR = 4,
    KEEL_LLVM_BRIDGE_IO_ERROR = 5,
    KEEL_LLVM_BRIDGE_EMIT_FAILED = 6,
    KEEL_LLVM_BRIDGE_LINK_FAILED = 7,
    KEEL_LLVM_BRIDGE_INTERNAL_ERROR = 8,
    KEEL_LLVM_BRIDGE_UNAVAILABLE = 9
};

/* Fallible calls accept an optional caller-owned diagnostic, cleared on success.
 * On failure message holds a NUL-terminated diagnostic, possibly truncated.
 */
typedef struct keel_llvm_bridge_error {
    char message[512];
} keel_llvm_bridge_error;

typedef uint32_t keel_llvm_bridge_target_kind;
enum {
    KEEL_LLVM_BRIDGE_NATIVE = 1,
    KEEL_LLVM_BRIDGE_WASM32 = 2,
    KEEL_LLVM_BRIDGE_WASM64 = 3
};

typedef struct keel_llvm_bridge_target {
    keel_llvm_bridge_target_kind kind;
    /* NULL or empty selects the default host triple for Native. Wasm requires
     * an explicit LLVM target triple matching the selected pointer width.
     */
    const char *triple;
} keel_llvm_bridge_target;

typedef struct keel_llvm_bridge_cgu_options {
    keel_llvm_bridge_target target;
    uint32_t codegen_opt_level; /* LLVM machine code generation level: 0, 2 or 3. */
    uint32_t position_independent; /* 0 or 1. Use 1 for layered Wasm objects. */
    /* Published .dwo name to embed in the object. NULL disables split DWARF.
     * The CGU copies this string during create. When enabled, the caller
     * supplies split-DWARF metadata in the loaded IR using the same name.
     */
    const char *split_dwarf_name;
} keel_llvm_bridge_cgu_options;

typedef struct keel_llvm_bridge_target_info {
    const char *triple;
    const char *data_layout;
} keel_llvm_bridge_target_info;

typedef uint32_t keel_llvm_bridge_link_kind;
enum {
    KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE = 1,
    KEEL_LLVM_BRIDGE_NATIVE_SHARED = 2,
    KEEL_LLVM_BRIDGE_WASM_STANDALONE = 3,
    KEEL_LLVM_BRIDGE_WASM_LAYERED = 4
};

typedef struct keel_llvm_bridge_link_options {
    keel_llvm_bridge_target target;
    keel_llvm_bridge_link_kind kind;
    const char *output_path;
    /* Ordered linker inputs and options, including any runtime and SDK inputs.
     * The bridge supplies the driver, target, link mode and output selection.
     * Arguments must leave those selections intact.
     */
    const char *const *arguments;
    size_t argument_count;
} keel_llvm_bridge_link_options;

/* All calls are synchronous. Argument storage is borrowed for the call.
 * Both options and out_cgu are required for create. On success create returns
 * a caller-owned handle and retains its own target configuration. On failure
 * it clears out_cgu when supplied. Use a handle from one thread at a time.
 *
 * Use create, load_ir or begin_module/finish_module, optional optimization and
 * emissions, then destroy. After create
 * and before load_ir, get_target_info can be called to build target-specific
 * IR. It requires out_target and returns the resolved triple and LLVM data
 * layout of the same target machine used for object emission. Both strings
 * are NUL-terminated, owned by the CGU, and valid until destroy. On failure
 * it sets both fields to NULL when out_target is supplied.
 *
 * load_ir parses and verifies once using LLVM assembly bytes with no trailing
 * NUL required. The module must agree with the CGU triple and data layout
 * when they are present in the assembly. optimize runs the LLVM NewPM pipeline
 * once at the selected IR optimization level (0 through 3).
 * run_coroutine_passes runs only the LLVM coroutine pipeline on a loaded CGU.
 * emit_ir and
 * emit_bitcode can be called repeatedly on a loaded or optimized CGU. Bitcode
 * includes a ThinLTO summary and hash when thin_lto is 1, or is regular LLVM
 * bitcode usable for full LTO when thin_lto is 0. emit_object writes a relocatable
 * object and, when split DWARF is enabled, a sidecar. Supply both a nonempty
 * split_dwarf_name at create and a nonempty split_dwarf_output_path at emit,
 * or pass NULL for both. An empty string or mismatched settings are an
 * INVALID_ARGUMENT. Targets without split-DWARF support return
 * UNSUPPORTED_TARGET when split_dwarf_name is set. The output paths can be
 * temporary. The caller can publish both files after emission succeeds, and
 * the object references the configured name regardless of the sidecar's
 * emission path. After a load failure, an optimization pipeline failure or an
 * object emission attempt the only operation on the handle is destroy.
 * Destroy releases dependent builders and passes,
 * the module, the context, and the target machine in that order. Passing
 * NULL to destroy is valid.
 *
 * Emit and link require a nonempty output path. Link takes options with at
 * least one input, independently of any live CGU. Serialize linker calls
 * within a process. Native link uses a host-compatible target and a Native
 * link kind. Wasm link uses a Wasm target and a Wasm link kind. Inputs must be
 * compatible with the selected target. The caller owns the output files and
 * may discard partial files after an I/O, emit or link failure.
 */

/* Target queries select the host for a NULL or empty triple. The string
 * queries require room for a terminating NUL and clear the buffer on failure
 * when cap is nonzero. canonical_layout_target writes the resolved LLVM
 * triple, pointer size in bytes and endianness ("little" or "big"), separated
 * by spaces. is_host_target returns 1 for a compatible native triple, else 0.
 *
 * layout_query accepts LLVM type declarations (NULL for none) and a type
 * expression such as "%Pair", "ptr", or "{ i8, i32 }". A bare identified
 * struct name is also accepted. It returns allocation size and ABI alignment
 * in bytes and a NUL-terminated JSON array of immediate struct field offsets
 * in bytes (empty array for other types). All three outputs are required.
 * Outputs are cleared on failure. Only fixed-size types and void are
 * supported. Void has size 0 and alignment 1.
 *
 * write_archive requires at least one member. The archive is deterministic,
 * has a symbol table, and uses the format indicated by its first member.
 */
enum {
    KEEL_LLVM_BRIDGE_SANITIZER_NONE = 0,
    KEEL_LLVM_BRIDGE_SANITIZER_ADDRESS = 1,
    KEEL_LLVM_BRIDGE_SANITIZER_THREAD = 2
};

enum {
    KEEL_LLVM_BRIDGE_PIR_FLAG_ENTRY           = 1u << 0,
    KEEL_LLVM_BRIDGE_PIR_FLAG_LINE_TABLES     = 1u << 1,
    KEEL_LLVM_BRIDGE_PIR_FLAG_SHARED          = 1u << 2,
    KEEL_LLVM_BRIDGE_PIR_FLAG_EXPORT_ONLY     = 1u << 3,
    KEEL_LLVM_BRIDGE_PIR_FLAG_PACKAGE_OBJECT  = 1u << 4,
    KEEL_LLVM_BRIDGE_PIR_FLAG_COFF_EXE        = 1u << 5,
    KEEL_LLVM_BRIDGE_PIR_FLAG_TLS_PIC         = 1u << 6,
    KEEL_LLVM_BRIDGE_PIR_FLAG_BENCH_PROFILE   = 1u << 7,
    KEEL_LLVM_BRIDGE_PIR_FLAG_LEGACY_SPAWN    = 1u << 8,
    KEEL_LLVM_BRIDGE_PIR_FLAG_COMPACT_WASM    = 1u << 9,
    KEEL_LLVM_BRIDGE_PIR_FLAG_DEFINES_VTABLES = 1u << 10
};

typedef struct keel_llvm_bridge_pir_options {
    uint32_t opt_level;           /* 0, 2, 3, 4(Os), 5(Oz) */
    uint32_t flags;               /* KEEL_LLVM_BRIDGE_PIR_FLAG_* bitmask */
    uint32_t sanitizer;           /* KEEL_LLVM_BRIDGE_SANITIZER_* */
    uint32_t shard_fn_count;      /* 0 => define all non-extern/non-imported funcs */
    const uint32_t *shard_fn_ids; /* sorted FuncId subset to define in this CGU */
    const char *module_name;      /* nullable -> "<pir>" */
} keel_llvm_bridge_pir_options;

#ifndef KEEL_LLVM_BRIDGE_USE_STUBS
/* Executables using object emission or linking must dispatch
 * "__internal_llvm_worker <request>" to this function and return its exit code.
 * This entry point runs once in a dedicated child process.
 */
int32_t keel_llvm_bridge_worker_entry(const char *request_path);

/* Return the compressed size including gzip framing, or -1 on failure. */
int64_t keel_llvm_bridge_gzip_size(const uint8_t *data, int64_t size);
/* Write JSON records (name, flags, kind, size) from a Wasm object or archive.
 * Flags and kind use the WebAssembly linking convention. */
keel_llvm_bridge_status keel_llvm_bridge_wasm_symbols(
    const char *path, const char *output_path, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_default_host_triple(char *buf, size_t cap);
int32_t keel_llvm_bridge_is_host_target(const char *triple);
keel_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(
    const char *triple, char *buf, size_t cap);
keel_llvm_bridge_status keel_llvm_bridge_layout_query(
    const char *triple, const char *ir_decls, const char *type_name,
    uint64_t *out_size, uint64_t *out_align, char *out_field_offsets_json,
    size_t json_cap, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_create(
    const keel_llvm_bridge_cgu_options *options,
    keel_llvm_bridge_cgu **out_cgu, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(
    const keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_target_info *out_target,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(
    keel_llvm_bridge_cgu *cgu, const char *ir, size_t ir_size,
    keel_llvm_bridge_error *error);
/* Lower an immutable zero-copy CBPIR v1 binary blob directly into the CGU's
 * LLVM module via llvm::IRBuilder, bypassing textual IR parsing. Transitions
 * the CGU from Created to Loaded and verifies the resulting LLVM module.
 */
keel_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(
    keel_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const keel_llvm_bridge_pir_options *options, keel_llvm_bridge_error *error);
/* Begin construction of a target-configured module. The output is a borrowed
 * LLVMModuleRef (the void pointer keeps LLVM headers out of this ABI). Build
 * into it with the LLVM C API, disposing builders before finish_module.
 * Never dispose the module or its context. The borrow ends at finish_module
 * or destroy. finish_module verifies the module and closes it to mutation.
 */
keel_llvm_bridge_status keel_llvm_bridge_cgu_begin_module(
    keel_llvm_bridge_cgu *cgu, const char *name, void **out_module, keel_llvm_bridge_error *error);
/* Borrow the immutable, versioned LLVM C API dispatch table used by the
 * compiler's module builder. An unsupported version returns NULL. */
const void *keel_llvm_bridge_module_api(uint32_t version);
keel_llvm_bridge_status keel_llvm_bridge_cgu_finish_module(
    keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_error *error);
/* Load bitcode with an empty triple and data layout into a native CGU.
 * The caller must supply IR lowered for a portable 64-bit native ABI. */
keel_llvm_bridge_status keel_llvm_bridge_cgu_load_portable_bitcode(
    keel_llvm_bridge_cgu *cgu, const char *path, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_optimize(
    keel_llvm_bridge_cgu *cgu, uint32_t opt_level, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(
    keel_llvm_bridge_cgu *cgu, uint32_t opt_level, uint32_t sanitizer,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(
    keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(
    keel_llvm_bridge_cgu *cgu, const char *output_path, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(
    keel_llvm_bridge_cgu *cgu, const char *output_path, uint32_t thin_lto,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(
    keel_llvm_bridge_cgu *cgu, const char *output_path,
    const char *split_dwarf_output_path, keel_llvm_bridge_error *error);
void keel_llvm_bridge_cgu_destroy(keel_llvm_bridge_cgu *cgu);
keel_llvm_bridge_status keel_llvm_bridge_write_archive(
    const char *output_path, const char *const *member_paths, size_t member_count,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_link_native(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_link_wasm(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error);
/* Relocate a single native object against target-process symbols exported over
 * AF_UNIX UDS using LLVMJITLink (or the ELF64 x86_64 UDS microkernel fallback)
 * and commit a W^X slab atomically into slot_index. */
keel_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(
    const char *object_path, const char *uds_socket_path,
    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t *out_entry_addr, uint64_t *out_epoch,
    keel_llvm_bridge_error *error);
/* Link and execute native relocatable objects in memory using LLVM ORC JITLink
 * inside a forked child process, isolating exit/signals/stdio from the host. */
keel_llvm_bridge_status keel_llvm_bridge_jit_run_objects(
    const char *const *object_paths,
    size_t object_count,
    const char *runtime_dylib_path,
    int argc,
    const char *const *argv,
    int *out_exit_code,
    char *error_buf);
#else
/* Standalone compile/link smoke tests can opt in to these temporary stubs. */
static inline keel_llvm_bridge_status keel_llvm_bridge_stub_error(keel_llvm_bridge_error *error)
{
    const char message[] = "LLVM bridge implementation unavailable";
    if (error != NULL) {
        memcpy(error->message, message, sizeof(message));
    }
    return KEEL_LLVM_BRIDGE_UNAVAILABLE;
}

static inline int64_t keel_llvm_bridge_gzip_size(const uint8_t *data, int64_t size)
{
    (void)data;
    (void)size;
    return -1;
}

static inline keel_llvm_bridge_status keel_llvm_bridge_wasm_symbols(
    const char *path, const char *output_path, keel_llvm_bridge_error *error)
{
    (void)path;
    (void)output_path;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_default_host_triple(char *buf, size_t cap)
{
    if (buf != NULL && cap != 0) {
        buf[0] = '\0';
    }
    return KEEL_LLVM_BRIDGE_UNAVAILABLE;
}

static inline int32_t keel_llvm_bridge_is_host_target(const char *triple)
{
    (void)triple;
    return 0;
}

static inline keel_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(
    const char *triple, char *buf, size_t cap)
{
    (void)triple;
    return keel_llvm_bridge_default_host_triple(buf, cap);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_layout_query(
    const char *triple, const char *ir_decls, const char *type_name,
    uint64_t *out_size, uint64_t *out_align, char *out_field_offsets_json,
    size_t json_cap, keel_llvm_bridge_error *error)
{
    (void)triple;
    (void)ir_decls;
    (void)type_name;
    if (out_size != NULL) {
        *out_size = 0;
    }
    if (out_align != NULL) {
        *out_align = 0;
    }
    if (out_field_offsets_json != NULL && json_cap != 0) {
        out_field_offsets_json[0] = '\0';
    }
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_create(
    const keel_llvm_bridge_cgu_options *options,
    keel_llvm_bridge_cgu **out_cgu, keel_llvm_bridge_error *error)
{
    (void)options;
    if (out_cgu != NULL) {
        *out_cgu = NULL;
    }
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(
    const keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_target_info *out_target,
    keel_llvm_bridge_error *error)
{
    (void)cgu;
    if (out_target != NULL) {
        out_target->triple = NULL;
        out_target->data_layout = NULL;
    }
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(
    keel_llvm_bridge_cgu *cgu, const char *ir, size_t ir_size,
    keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)ir;
    (void)ir_size;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(
    keel_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const keel_llvm_bridge_pir_options *options, keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)pir_blob;
    (void)pir_size;
    (void)options;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_begin_module(
    keel_llvm_bridge_cgu *cgu, const char *name, void **out_module, keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)name;
    if (out_module != NULL)
        *out_module = NULL;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_finish_module(
    keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_error *error)
{
    (void)cgu;
    return keel_llvm_bridge_stub_error(error);
}

static inline const void *keel_llvm_bridge_module_api(uint32_t version)
{
    (void)version;
    return NULL;
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_optimize(
    keel_llvm_bridge_cgu *cgu, uint32_t opt_level, keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)opt_level;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(
    keel_llvm_bridge_cgu *cgu, uint32_t opt_level, uint32_t sanitizer,
    keel_llvm_bridge_error *error)
{
    (void)sanitizer;
    return keel_llvm_bridge_cgu_optimize(cgu, opt_level, error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(
    keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_error *error)
{
    (void)cgu;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(
    keel_llvm_bridge_cgu *cgu, const char *output_path, keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)output_path;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(
    keel_llvm_bridge_cgu *cgu, const char *output_path, uint32_t thin_lto,
    keel_llvm_bridge_error *error)
{
    (void)thin_lto;
    return keel_llvm_bridge_cgu_emit_ir(cgu, output_path, error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(
    keel_llvm_bridge_cgu *cgu, const char *output_path,
    const char *split_dwarf_output_path, keel_llvm_bridge_error *error)
{
    (void)cgu;
    (void)output_path;
    (void)split_dwarf_output_path;
    return keel_llvm_bridge_stub_error(error);
}

static inline void keel_llvm_bridge_cgu_destroy(keel_llvm_bridge_cgu *cgu)
{
    (void)cgu;
}

static inline keel_llvm_bridge_status keel_llvm_bridge_write_archive(
    const char *output_path, const char *const *member_paths, size_t member_count,
    keel_llvm_bridge_error *error)
{
    (void)output_path;
    (void)member_paths;
    (void)member_count;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_link_native(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error)
{
    (void)options;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_link_wasm(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error)
{
    (void)options;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(
    const char *object_path, const char *uds_socket_path,
    const char *entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t *out_entry_addr, uint64_t *out_epoch,
    keel_llvm_bridge_error *error)
{
    (void)object_path;
    (void)uds_socket_path;
    (void)entry_symbol;
    (void)slot_index;
    (void)addr_hint;
    if (out_entry_addr != NULL) *out_entry_addr = 0;
    if (out_epoch != NULL) *out_epoch = 0;
    return keel_llvm_bridge_stub_error(error);
}

static inline keel_llvm_bridge_status keel_llvm_bridge_jit_run_objects(
    const char *const *object_paths,
    size_t object_count,
    const char *runtime_dylib_path,
    int argc,
    const char *const *argv,
    int *out_exit_code,
    char *error_buf)
{
    (void)object_paths;
    (void)object_count;
    (void)runtime_dylib_path;
    (void)argc;
    (void)argv;
    if (out_exit_code != NULL) *out_exit_code = 0;
    if (error_buf != NULL) {
        const char message[] = "LLVM bridge implementation unavailable";
        memcpy(error_buf, message, sizeof(message));
    }
    return KEEL_LLVM_BRIDGE_UNAVAILABLE;
}
#endif

#ifdef __cplusplus
}
#endif

#endif
