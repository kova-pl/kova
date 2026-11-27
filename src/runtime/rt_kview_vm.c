#include "keel/runtime/rt_kview_vm.h"

#include <string.h>

enum {
    MODE_NATIVE = 1, MODE_PACKAGE = 2,
    HEADER_SIZE = 32, DIRECTORY_ENTRY_SIZE = 16,
    IMPORT_SIZE = 24, PROGRAM_ENTRY_SIZE = 12,
    FEATURE_SANDBOX_PKG = 1u << 1,
};

static uint16_t u16(const uint8_t* p) {
    return (uint16_t)(p[0] | (uint16_t)p[1] << 8);
}

static uint32_t u32(const uint8_t* p) {
    return (uint32_t)u16(p) | (uint32_t)u16(p + 2) << 16;
}

static KeelKviewStatus prepare(KeelKviewModule* out, const uint8_t* bytes, size_t length,
                               uint8_t mode, KeelKviewVerify verify, void* context) {
    const bool sandbox = mode == MODE_PACKAGE;
    if (length < HEADER_SIZE || u32(bytes) != UINT32_C(0x3157564b) ||
        u16(bytes + 4) != 1 || u16(bytes + 6) != 0 || u32(bytes + 16) != length ||
        (!sandbox && ((u32(bytes + 8) & FEATURE_SANDBOX_PKG) != 0 ||
                      u32(bytes + 12) != (UINT32_C(0x10000) | sizeof(void*)))))
        return KEEL_KVIEW_MODULE_REJECTED;
    if (!verify(context, bytes, length, sandbox)) return KEEL_KVIEW_MODULE_REJECTED;

    KeelKviewModule module = {0};
    const uint16_t count = u16(bytes + 28);
    if (count > (length - HEADER_SIZE) / DIRECTORY_ENTRY_SIZE)
        return KEEL_KVIEW_MODULE_REJECTED;
    for (uint16_t i = 0; i < count; ++i) {
        const uint8_t* entry = bytes + HEADER_SIZE + i * DIRECTORY_ENTRY_SIZE;
        const uint32_t offset = u32(entry + 4);
        const uint32_t size = u32(entry + 8);
        if (offset > length || size > length - offset) return KEEL_KVIEW_MODULE_REJECTED;
        const KeelKviewSection section = {bytes + offset, size, u32(entry + 12)};
        switch (u32(entry)) {
            case 0x50525453: module.strings = section; break;   /* STRP */
            case 0x4c595453: module.styles = section; break;    /* STYL */
            case 0x504d4946: module.fields = section; break;    /* FIMP */
            case 0x504d4943: module.callbacks = section; break; /* CIMP */
            case 0x444c4843: module.children = section; break;  /* CHLD */
            case 0x474f5250: module.programs = section; break;  /* PROG */
            default: break; /* Optional SSR and source map sections. */
        }
    }
    if (!module.strings.bytes || !module.styles.bytes || !module.fields.bytes ||
        !module.callbacks.bytes || !module.children.bytes || !module.programs.count)
        return KEEL_KVIEW_MODULE_REJECTED;

    module.mode = mode;
    *out = module;
    return KEEL_KVIEW_OK;
}

KeelKviewStatus keel_kview_prepare_native(KeelKviewModule* out, const uint8_t* bytes,
                                        size_t length, KeelKviewVerify verify, void* context) {
    if (!out) return KEEL_KVIEW_INVALID_ARGUMENT;
    *out = (KeelKviewModule){0};
    if (!bytes || !verify) return KEEL_KVIEW_INVALID_ARGUMENT;
    return prepare(out, bytes, length, MODE_NATIVE, verify, context);
}

KeelKviewStatus keel_kview_prepare_package(KeelKviewModule* out, const uint8_t* bytes,
                                         size_t length, const KeelViewTrustedRoot* roots,
                                         size_t root_count, KeelKviewVerify verify, void* context,
                                         KeelViewPackageStatus* package_status) {
    if (!out) return KEEL_KVIEW_INVALID_ARGUMENT;
    *out = (KeelKviewModule){0};
    if (!verify) return KEEL_KVIEW_INVALID_ARGUMENT;
    KeelViewPackage package;
    const KeelViewPackageStatus status = keel_kviewpkg_verify(bytes, length, roots, root_count,
                                                             &package);
    if (package_status) *package_status = status;
    if (status != KEEL_VPKG_OK) return KEEL_KVIEW_PACKAGE_REJECTED;
    return prepare(out, package.payload, package.payload_len, MODE_PACKAGE, verify, context);
}
