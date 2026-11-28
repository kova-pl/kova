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
    KeelKviewSection agents; /* Optional verified v1.1 metadata for the host. */
} KeelKviewModule;

/* Trusted host hook. Return true only after verify_kview_module succeeds
 * on this exact span, using sandbox_mode and the host's .bmeta registry.
 * This includes AGNT validation when present, even for render-only hosts.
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

typedef enum {
    KEEL_KVIEW_BOOL = 1, KEEL_KVIEW_I32, KEEL_KVIEW_I64, KEEL_KVIEW_U32,
    KEEL_KVIEW_U64, KEEL_KVIEW_F32, KEEL_KVIEW_F64, KEEL_KVIEW_STRING,
    KEEL_KVIEW_SIGNAL_HANDLE, KEEL_KVIEW_ENUM_TAG,
} KeelKviewCodec;

typedef enum {
    KEEL_KVIEW_VIEW, KEEL_KVIEW_TEXT, KEEL_KVIEW_IMAGE, KEEL_KVIEW_SCROLL,
    KEEL_KVIEW_VIRTUAL_LIST, KEEL_KVIEW_INPUT, KEEL_KVIEW_CANVAS, KEEL_KVIEW_OVERLAY,
} KeelKviewPrimitive;

typedef struct {
    const char* data;
    size_t length;
} KeelKviewText;

/* Scalars carry their exact low bits. A string carries a byte span. */
typedef struct {
    KeelKviewCodec codec;
    uint64_t bits;
    KeelKviewText text;
} KeelKviewValue;

typedef enum {
    KEEL_KVIEW_WHEN_SCOPE, KEEL_KVIEW_EACH_SCOPE, KEEL_KVIEW_CHILD_SCOPE,
} KeelKviewScopeKind;

/* Stable identity compares the chain by value, from the outermost scope
 * through the local structural slot. Scope pointers are frame-local. */
typedef struct KeelKviewScope {
    const struct KeelKviewScope* parent;
    uint64_t key;
    uint32_t structural_slot_id;
    KeelKviewScopeKind kind;
} KeelKviewScope;

typedef struct {
    const KeelKviewScope* scope;
    uint32_t structural_slot_id;
} KeelKviewLocation;

typedef enum {
    KEEL_KVIEW_EVENT_VOID, KEEL_KVIEW_PURE_MEMO, KEEL_KVIEW_PACKAGE_HOST_FN,
    KEEL_KVIEW_PURE_CHANGE_VALIDATOR, KEEL_KVIEW_AGENT_ACTION_ENTRY,
} KeelKviewCallbackRole;

typedef struct {
    uint64_t callback_id;
    uint64_t signature_id;
    uint64_t generation;
    uint32_t event_id;
    bool sandboxed;
} KeelKviewEvent;

typedef enum {
    KEEL_KVIEW_CREATE_NODE, KEEL_KVIEW_SET_PROP, KEEL_KVIEW_SET_TEXT,
    KEEL_KVIEW_BIND_EVENT, KEEL_KVIEW_CLOSE_NODE,
} KeelKviewOpKind;

typedef struct {
    KeelKviewLocation location;
    KeelKviewOpKind kind;
    uint16_t property_id;
    uint8_t primitive;
    uint8_t dirty_tier;
    uint8_t boundary_flags;
    union {
        KeelKviewValue value;
        KeelKviewEvent event;
    } data;
} KeelKviewOp;

typedef struct {
    const KeelKviewModule* module;
    const void* owner;
    size_t owner_size;
    uint64_t owner_type_id;
} KeelKviewBinding;

typedef bool (*KeelKviewInvoke)(void* context, KeelKviewLocation location,
                               const KeelKviewValue* args, size_t arg_count,
                               KeelKviewValue* result);

typedef struct {
    const KeelKviewCodec* parameters;
    size_t parameter_count;
    KeelKviewCodec result_codec; /* Zero denotes void. */
    bool package_callable;
    KeelKviewInvoke invoke;
} KeelKviewCallback;

/* Hooks are trusted, synchronous, allocation-free host adapters for the
 * same registry and state snapshot used to admit the modules. Slot and
 * signal strings may borrow that snapshot through the end of execution.
 * Callback results must remain readable until copied after invoke returns.
 * Package bindings use read_slot by schema ID and ignore the owner pointer.
 * The host advances generation whenever retained event bindings expire. */
typedef struct {
    void* context;
    uint64_t generation;
    uint8_t platform_mask;
    bool (*read_slot)(void*, KeelKviewLocation, uint64_t owner_type_id, uint32_t field_id,
                      KeelKviewCodec codec, KeelKviewValue*);
    bool (*read_signal)(void*, KeelKviewLocation, uint64_t owner_type_id, uint32_t field_id,
                        uint64_t handle, KeelKviewValue*);
    bool (*resolve_callback)(void*, uint64_t callback_id, uint64_t signature_id,
                             KeelKviewCallbackRole, KeelKviewCallback*);
    bool (*resolve_child)(void*, KeelKviewLocation, uint64_t child_view_id,
                          uint64_t bmeta_contract_hash, KeelKviewBinding*);
    /* Supply this hook for keyed data. Absence selects positional keys.
     * A failed lookup aborts the frame. Keys must be unique within one Each. */
    bool (*each_key)(void*, KeelKviewLocation, uint32_t ordinal, uint64_t* key);
    /* Additional URL sinks defined by the host. Image.Text is always a URL
     * sink in package mode. Route redirects through the host egress policy. */
    bool (*is_url_property)(void*, KeelKviewPrimitive, uint16_t property_id);
} KeelKviewHost;

typedef struct {
    uint32_t nodes_emitted;
    uint64_t steps_executed;
    size_t arena_bytes_used;
    size_t heap_allocs;
} KeelKviewStats;

typedef struct {
    const KeelKviewOp* ops;
    size_t op_count;
    KeelKviewStats stats;
} KeelKviewFrame;

/* The arena is caller-owned and disjoint from inputs and out. Output and
 * all its slices last until the next use of that arena. The VM resets bump
 * cursors in O(1). A failure publishes no ops and preserves the previous
 * live node count. A success replaces the live count for this view.
 * Pass a budget for package execution. The host resets step usage with
 * keel_view_budget_begin_event at the event boundary. The VM charges
 * instructions, iteration starts, table scans and bulk string work.
 * Float expressions assume the host's default IEEE rounding environment.
 * Float ToString uses exact, locale-independent hexadecimal notation. */
KeelKviewStatus keel_kview_execute(const KeelKviewBinding* binding, const KeelKviewHost* host,
                                  KeelViewBudget* budget, void* arena, size_t arena_size,
                                  KeelKviewFrame* out);

/* Deliver a live BindEvent op with its arena still valid. Package event
 * dispatch requires the same view budget and charges one step. */
KeelKviewStatus keel_kview_dispatch_event(const KeelKviewHost* host, KeelViewBudget* budget,
                                         const KeelKviewOp* event,
                                         const KeelKviewValue* args, size_t arg_count);

#ifdef __cplusplus
}
#endif
