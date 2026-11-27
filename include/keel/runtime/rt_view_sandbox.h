#pragma once

#include "keel/runtime/rt_ed25519.h"

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_VPKG_VERSION = 1,
    KEEL_VPKG_KEY_ID_SIZE = 8,
    KEEL_VPKG_HEADER_SIZE = 85,
};

typedef enum {
    KEEL_VPKG_OK = 0,
    KEEL_VPKG_ERR_FORMAT,
    KEEL_VPKG_ERR_UNTRUSTED_KEY,
    KEEL_VPKG_ERR_BAD_SIG,
} KeelViewPackageStatus;

typedef struct {
    uint8_t key_id[KEEL_VPKG_KEY_ID_SIZE];
    uint8_t public_key[KEEL_ED25519_PUBLIC_KEY_SIZE];
} KeelViewTrustedRoot;

typedef struct {
    const uint8_t* manifest;
    size_t manifest_len;
    const uint8_t* payload;
    size_t payload_len;
} KeelViewPackage;

/* v1 wire layout, without padding:
 *   [0,4)   "KVPK"             [4,5)   version
 *   [5,13)  opaque key ID       [13,77) Ed25519 signature
 *   [77,81) payload length LE  [81,85) manifest length LE
 *   [85,end) manifest followed by payload, without trailing bytes
 *
 * The pure Ed25519 message is bytes [0,13) followed by [77,end).
 * The manifest must be shortest-form UTF-8 and is authenticated verbatim.
 * The producer and consumer define its serialization and metadata schema.
 * Each key ID must select one root from the host's immutable trust table.
 * out_view must be disjoint from the inputs. Success borrows spans into
 * pkg_bytes. Keep those bytes alive and unchanged while consuming the spans.
 * Failure clears both output spans. */
KeelViewPackageStatus keel_kviewpkg_verify(const uint8_t* pkg_bytes, size_t pkg_len,
                                          const KeelViewTrustedRoot* trusted_root_pubkeys,
                                          size_t root_count, KeelViewPackage* out_view);

enum {
    KEEL_VIEW_DEFAULT_MAX_NODES = 200000,
    KEEL_VIEW_DEFAULT_MAX_DEPTH = 1024,
    KEEL_VIEW_DEFAULT_MAX_EVENT_STEPS = 100000,
};

typedef enum {
    KEEL_VBUDGET_OK = 0,
    KEEL_VBUDGET_NODE_LIMIT,
    KEEL_VBUDGET_DEPTH_LIMIT,
    KEEL_VBUDGET_STEP_LIMIT,
    KEEL_VBUDGET_EGRESS_DENIED,
} KeelViewBudgetStatus;

/* A host-owned ledger per view. The host serializes access and keeps the
 * borrowed allowlist and its strings alive and immutable. The view cannot
 * access the ledger directly or replenish its own budget. */
typedef struct {
    uint32_t max_view_nodes;
    uint32_t live_view_nodes;
    uint32_t max_view_depth;
    uint32_t current_depth;
    uint32_t max_event_steps;
    uint32_t event_steps_used;
    const char* const* allowed_egress_hosts;
    size_t allowed_egress_host_count;
} KeelViewBudget;

void keel_view_budget_init(KeelViewBudget* budget,
                           const char* const* allowed_egress_hosts, size_t host_count);
void keel_view_budget_begin_event(KeelViewBudget* budget);

/* A failed operation leaves the ledger untouched. Release operations at zero
 * return the corresponding limit status. The host unwinds the view on error. */
KeelViewBudgetStatus keel_view_budget_alloc_node(KeelViewBudget* budget);
KeelViewBudgetStatus keel_view_budget_free_node(KeelViewBudget* budget);
KeelViewBudgetStatus keel_view_budget_enter_depth(KeelViewBudget* budget);
KeelViewBudgetStatus keel_view_budget_leave_depth(KeelViewBudget* budget);
KeelViewBudgetStatus keel_view_budget_charge_steps(KeelViewBudget* budget, uint64_t steps);

/* URLs and patterns are NUL-terminated. Exact host matching is ASCII
 * case-insensitive and supports DNS names, canonical dotted IPv4 and bracketed
 * IPv6 literals. A *.domain pattern matches only proper DNS subdomains.
 * A permitted host applies to HTTP and HTTPS at any valid port. The host must
 * check the URL of each outbound request, including redirect destinations. */
KeelViewBudgetStatus keel_view_sandbox_check_egress(const KeelViewBudget* budget,
                                                    const char* url);

#ifdef __cplusplus
}
#endif
