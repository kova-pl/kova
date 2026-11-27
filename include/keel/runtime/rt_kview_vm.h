#pragma once

#include "keel/runtime/rt_view_sandbox.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    KEEL_KVIEW_OK = KEEL_VBUDGET_OK,
    KEEL_KVIEW_NODE_LIMIT = KEEL_VBUDGET_NODE_LIMIT,
    KEEL_KVIEW_DEPTH_LIMIT = KEEL_VBUDGET_DEPTH_LIMIT,
    KEEL_KVIEW_STEP_LIMIT = KEEL_VBUDGET_STEP_LIMIT,
    KEEL_KVIEW_EGRESS_DENIED = KEEL_VBUDGET_EGRESS_DENIED,
    KEEL_KVIEW_INVALID_ARGUMENT,
    KEEL_KVIEW_PACKAGE_REJECTED,
    KEEL_KVIEW_MODULE_REJECTED,
    KEEL_KVIEW_ARENA_FULL,
    KEEL_KVIEW_BINDING_ERROR,
    KEEL_KVIEW_ARITHMETIC_ERROR,
    KEEL_KVIEW_DUPLICATE_KEY,
    KEEL_KVIEW_STALE_EVENT,
} KeelKviewStatus;

typedef struct {
    const uint8_t* bytes;
    uint32_t length;
    uint32_t count;
} KeelKviewSection;

/* Host-owned handle. Initialize only through a prepare function and keep
 * the handle and its backing bytes immutable and alive during execution. */
typedef struct {
    KeelKviewSection strings, styles, fields, callbacks, children, programs;
    uint8_t mode;
} KeelKviewModule;

/* Trusted host hook. Return true only after verify_kview_module succeeds
 * on this exact span, using sandbox_mode and the host's .bmeta registry.
 * Verification happens at load time. A failed prepare clears out. */
typedef bool (*KeelKviewVerify)(void* context, const uint8_t* bytes, size_t length,
                               bool sandbox_mode);

KeelKviewStatus keel_kview_prepare_native(KeelKviewModule* out, const uint8_t* bytes,
                                        size_t length, KeelKviewVerify verify, void* context);

/* The signature check precedes the bytecode verifier. package_status is
 * optional and reports the envelope verification result. */
KeelKviewStatus keel_kview_prepare_package(KeelKviewModule* out, const uint8_t* bytes,
                                         size_t length, const KeelViewTrustedRoot* roots,
                                         size_t root_count, KeelKviewVerify verify, void* context,
                                         KeelViewPackageStatus* package_status);

#ifdef __cplusplus
}
#endif
