/* Frozen bootstrap compilers and the first objects they generate may use
 * these entry points. Application runtime archives omit them. */
#include "keel/runtime/rt_internal.h"

#include <stdlib.h>

typedef struct {
    keel_evidence_frame_t frame;
    keel_cleanup_node_t cleanup;
    keel_ctx_evidence_t entry;
} seed_context_binding_t;

static void seed_context_release(void* context, keel_cleanup_reason_t reason) {
    (void)reason;
    free(context);
}

void keel_ctx_push(uint64_t id, const void* value);
void keel_ctx_pop(uint64_t id);
const void* keel_ctx_get(uint64_t id);

void keel_ctx_push(uint64_t id, const void* value) {
    seed_context_binding_t* binding = malloc(sizeof(*binding));
    if (!binding) keel_trap("cannot allocate bootstrap context binding");
    binding->entry = (keel_ctx_evidence_t){id, value};
    binding->frame = (keel_evidence_frame_t){NULL, &binding->entry};
    keel_cleanup_push(&binding->cleanup, KEEL_CLEANUP_KIND_EVIDENCE, seed_context_release, &binding->frame);
}

void keel_ctx_pop(uint64_t id) {
    for (keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node->fn != seed_context_release) continue;
        seed_context_binding_t* binding = node->ctx;
        if (binding->entry.type_id == id) {
            if (!keel_cleanup_try_remove(node)) keel_trap("invalid bootstrap context binding");
            free(binding);
        }
        return;
    }
}

const void* keel_ctx_get(uint64_t id) {
    for (const keel_cleanup_node_t* node = keel_cleanup_top(); node; node = node->prev) {
        if (node->fn != seed_context_release) continue;
        const seed_context_binding_t* binding = node->ctx;
        if (binding->entry.type_id == id) return binding->entry.value;
    }
    return keel_evidence_manager_get(id);
}
