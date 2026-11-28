#pragma once

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Process-wide counts for audited heap collections and HTTP wire storage.
 * Bytes count requested storage, and alloc_total includes failed attempts. */
int64_t keel_rt_audit_live_bytes(void);
int64_t keel_rt_audit_live_handles(void);
int64_t keel_rt_audit_alloc_total(void);

/* Fail one allocation after allowing fail_after_allocs attempts through.
 * Negative values are treated as zero. Arming resets the hit count.
 * Disarming cancels a pending failure and preserves the hit count. */
void keel_rt_audit_oom_arm(int64_t fail_after_allocs);
void keel_rt_audit_oom_disarm(void);
int64_t keel_rt_audit_oom_hits(void);

/* A Bytes handle uses the arena active at creation, or owns its heap storage.
 * The _owned functions always allocate on the heap.
 * Destroy releases heap storage. Arena storage lives until arena teardown.
 * Borrowed spans are valid until mutation or storage reclamation. The owner
 * must exclude those operations during span I/O. */
int64_t keel_bytes_create(int64_t capacity);
int64_t keel_bytes_create_owned(int64_t capacity);
int64_t keel_bytes_from_str(const char* text);
int64_t keel_bytes_from_str_owned(const char* text);
void keel_bytes_destroy(int64_t handle);
int64_t keel_bytes_len(int64_t handle);
int64_t keel_bytes_capacity(int64_t handle);
/* Stable components of the Keel Bytes value. The inline address is usable
 * only while the shared header has no external data and capacity is nonzero. */
int64_t keel_bytes_inline_address(int64_t handle);
int64_t keel_bytes_owner(int64_t handle);
char* keel_bytes_data(int64_t handle);
/* For a fresh receive buffer after its prefix has been initialized by I/O. */
void keel_bytes_commit(int64_t handle, int64_t length);
void keel_bytes_clear(int64_t handle);
/* Ensure room for extra bytes beyond the current length. Returns 1 on success. */
int32_t keel_bytes_reserve(int64_t handle, int64_t extra);
int32_t keel_bytes_is_arena_backed(int64_t handle);
int32_t keel_bytes_push(int64_t handle, int64_t byte);
int32_t keel_bytes_append(int64_t handle, int64_t source);
int32_t keel_bytes_append_str(int64_t handle, const char* text);
int64_t keel_bytes_at(int64_t handle, int64_t index);
int32_t keel_bytes_set(int64_t handle, int64_t index, int64_t byte);
int64_t keel_bytes_slice(int64_t handle, int64_t start, int64_t end);
int64_t keel_bytes_slice_owned(int64_t handle, int64_t start, int64_t end);
int32_t keel_bytes_eq(int64_t left, int64_t right);
int32_t keel_bytes_starts_with(int64_t handle, int64_t prefix);
int32_t keel_bytes_ends_with(int64_t handle, int64_t suffix);
/* Returns -1 if the start is out of bounds or the byte is absent. */
int64_t keel_bytes_index_of_byte(int64_t handle, int64_t byte, int64_t start);
int32_t keel_bytes_valid_text(int64_t handle);
/* Borrows a NUL-terminated buffer suffix, or returns NULL if it is out of
 * bounds or lacks a terminator. The caller validates text encoding. */
const char* keel_bytes_borrow_cstr(int64_t handle, int64_t start);
/* Returns a Keel-runtime string or NULL on invalid text or allocation failure. */
const char* keel_bytes_to_str(int64_t handle);
int32_t keel_bytes_has_text(const char* text);

/* Raw storage for contiguous elements. Size must be a multiple of the positive
 * power-of-two alignment. Headers and data use the scoped arena at creation,
 * or the heap. A zero handle represents failure or absence. */
int64_t keel_typed_buf_create(int64_t elem_size, int64_t elem_align, int64_t initial_cap);
int64_t keel_typed_buf_create_owned(int64_t elem_size, int64_t elem_align, int64_t initial_cap);
/* Returns the storage base when capacity is positive, including at length 0. */
int64_t keel_typed_buf_data(int64_t handle);
int64_t keel_typed_buf_len(int64_t handle);
int64_t keel_typed_buf_cap(int64_t handle);
/* Returns 1 on success, 0 on failure. Growth invalidates the old base pointer
 * and preserves the initialized prefix. The original buffer survives failure. */
int64_t keel_typed_buf_reserve(int64_t handle, int64_t needed_cap);
/* Publish initialized elements. Lengths outside [0, capacity] are ignored. */
void keel_typed_buf_set_len(int64_t handle, int64_t new_len);
void keel_typed_buf_clear(int64_t handle);
void keel_typed_buf_destroy(int64_t handle);
int32_t keel_typed_buf_is_arena_backed(int64_t handle);

/* Relaxed, word-sized backing storage for the legacy integer collections. */
int64_t keel_collection_words_create(int64_t count);
void keel_collection_words_destroy(int64_t address);
int64_t keel_collection_word_load(int64_t address, int64_t index);
void keel_collection_word_store(int64_t address, int64_t index, int64_t value);

/* Map control bytes contain only slot state. Keys and values stay in Keel. */
int64_t keel_map_control_create(int64_t capacity);
void keel_map_control_destroy(int64_t control);
int64_t keel_map_control_get(int64_t control, int64_t index);
void keel_map_control_set(int64_t control, int64_t index, int64_t state);
int64_t keel_collection_hash_string(const char* text);
int64_t keel_collection_mix_hash(int64_t hash);

#ifdef __cplusplus
}
#endif
