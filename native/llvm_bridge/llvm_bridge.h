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
 * Use create, load_ir, emit_object and destroy in that order. After create
 * and before load_ir, get_target_info can be called to build target-specific
 * IR. It requires out_target and returns the resolved triple and LLVM data
 * layout of the same target machine used for object emission. Both strings
 * are NUL-terminated, owned by the CGU, and valid until destroy. On failure
 * it sets both fields to NULL when out_target is supplied.
 *
 * load_ir parses and verifies once using LLVM assembly bytes with no trailing
 * NUL required. The module must agree with the CGU triple and data layout
 * when they are present in the assembly. emit_object writes a relocatable
 * object and, when split DWARF is enabled, a sidecar. Supply both a nonempty
 * split_dwarf_name at create and a nonempty split_dwarf_output_path at emit,
 * or pass NULL for both. An empty string or mismatched settings are an
 * INVALID_ARGUMENT. Targets without split-DWARF support return
 * UNSUPPORTED_TARGET when split_dwarf_name is set. The output paths can be
 * temporary. The caller can publish both files after emission succeeds, and
 * the object references the configured name regardless of the sidecar's
 * emission path. After a load failure or an emit attempt the only operation
 * on the handle is destroy. Destroy releases dependent builders and passes,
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

#ifndef KEEL_LLVM_BRIDGE_USE_STUBS
keel_llvm_bridge_status keel_llvm_bridge_cgu_create(
    const keel_llvm_bridge_cgu_options *options,
    keel_llvm_bridge_cgu **out_cgu, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(
    const keel_llvm_bridge_cgu *cgu, keel_llvm_bridge_target_info *out_target,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(
    keel_llvm_bridge_cgu *cgu, const char *ir, size_t ir_size,
    keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(
    keel_llvm_bridge_cgu *cgu, const char *output_path,
    const char *split_dwarf_output_path, keel_llvm_bridge_error *error);
void keel_llvm_bridge_cgu_destroy(keel_llvm_bridge_cgu *cgu);
keel_llvm_bridge_status keel_llvm_bridge_link_native(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error);
keel_llvm_bridge_status keel_llvm_bridge_link_wasm(
    const keel_llvm_bridge_link_options *options, keel_llvm_bridge_error *error);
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
#endif

#ifdef __cplusplus
}
#endif

#endif
