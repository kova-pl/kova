#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "kova/runtime/rt_mem.h"

#ifdef __cplusplus
extern "C" {
#endif

enum {
    KEEL_STR_TAG_SSO = 0x00,
    KEEL_STR_TAG_STATIC = 0x40,
    KEEL_STR_TAG_ISLAND = 0x80,
    KEEL_STR_TAG_MASK = 0xc0,
    KEEL_STR_INLINE_CAP = 23,
    KEEL_STR_VIEW_UNTERMINATED = 0x01,
    KEEL_STR_SLICE_OK = 0,
    KEEL_STR_SLICE_OUT_OF_RANGE = 1,
    KEEL_STR_SLICE_INVALID_BOUNDARY = 2,
    KEEL_CSTR_OK = 0,
    KEEL_CSTR_EMBEDDED_NUL = 1,
    KEEL_CSTR_OOM = 2,
};

typedef struct {
    union {
        struct {
            uint8_t buf[KEEL_STR_INLINE_CAP];
            uint8_t meta;
        } sso;
        struct {
#if UINTPTR_MAX == UINT32_MAX
#ifdef __cplusplus
            alignas(8)
#else
            _Alignas(8)
#endif
#endif
            const uint8_t* ptr;
#if UINTPTR_MAX == UINT32_MAX
            uint32_t ptr_high;
#endif
            keel_chunk_mgr_t* owner_island;
#if UINTPTR_MAX == UINT32_MAX
            uint32_t owner_high;
#endif
            uint32_t len;
            uint8_t pad[3];
            uint8_t meta;
        } view;
    } u;
} keel_str_t;

typedef keel_str_t keel_german_bytes_t;

bool keel_utf8_validate(const uint8_t* data, size_t len);
keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok);
/* Borrow a validated UTF-8 byte span without assuming a trailing NUL terminator.
 * Uses the borrowed non-static view tag (owner_island == NULL) so evacuation copies it out. */
keel_str_t keel_str_from_view(const uint8_t* data, size_t len, bool* ok);
/* lit must name valid UTF-8 with static lifetime. */
keel_str_t keel_str_from_static(const char* lit, size_t len);
/* NULL selects the process arena. Exhaustion traps. */
keel_str_t keel_str_evacuate(keel_str_t s, keel_chunk_mgr_t* dst_island);
/* ABI compatibility. Island values and slices borrow their storage. */
keel_str_t keel_str_retain(keel_str_t s);
void keel_str_release(keel_str_t s);
size_t keel_str_len(keel_str_t s);
const uint8_t* keel_str_data(const keel_str_t* s);
keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok);
bool keel_str_eq(keel_str_t a, keel_str_t b);
int32_t keel_str_cmp(keel_str_t a, keel_str_t b);
uint64_t keel_str_hash(keel_str_t s, uint64_t seed);
bool keel_str_is_sso(keel_str_t s);
bool keel_str_is_static(keel_str_t s);
bool keel_str_is_island(keel_str_t s);
bool keel_str_value_is_terminated(const keel_str_t* s);

/* Compiler entry points use explicit addresses on every target. */
/* Copy non-overlapping byte spans. Zero length permits null pointers. */
void keel_copy_bytes(void* dst, const void* src, size_t len);
void keel_str_value_concat(keel_str_t* out, const keel_str_t* a, const keel_str_t* b);
/* Copies a validated byte span and returns false on allocation failure. */
bool keel_str_value_try_copy(keel_str_t* out, const uint8_t* data, size_t len, uint32_t require_backing);
typedef struct {
    keel_str_t text;
    int64_t status;
} keel_str_snapshot_t;
/* Copies a validated byte span and reports allocation failure with oom_status. */
keel_str_snapshot_t keel_str_copy_snapshot(const uint8_t* data, size_t len, int64_t oom_status);
void keel_str_value_copy(keel_str_t* out, const uint8_t* data, size_t len, uint32_t require_backing);
void keel_str_value_evacuate(keel_str_t* out, const keel_str_t* s);
int64_t keel_str_value_byte_len(const keel_str_t* s);
int64_t keel_str_value_byte_at(const keel_str_t* s, int64_t index);
void keel_str_value_slice_bytes(keel_str_t* out, const keel_str_t* s, int64_t start, int64_t end);
int32_t keel_str_value_slice_checked(keel_str_t* out, const keel_str_t* s, int64_t start, int64_t end);
bool keel_str_value_eq(const keel_str_t* a, const keel_str_t* b);
int32_t keel_str_value_cmp(const keel_str_t* a, const keel_str_t* b);
uint64_t keel_str_value_hash(const keel_str_t* s, uint64_t seed);
bool keel_str_value_has_nul(const keel_str_t* s);
/* Borrow a C result for the lifetime promised by its FFI function. A null
 * owner distinguishes this view from storage allocated in a Keel island. */
void keel_str_value_borrow_cstr(keel_str_t* out, const char* s);
/* The scratch buffer must outlive the foreign call. */
const char* keel_str_value_cstr(const keel_str_t* s, char scratch[24]);
/* Checked FFI C-string adaptation: rejects embedded NUL with KEEL_CSTR_EMBEDDED_NUL
 * and materializes non-NUL-terminated views instead of returning raw pointers. */
const char* keel_str_value_try_cstr(const keel_str_t* s, char scratch[24], int32_t* status_out);
/* Address-taking FFI can hold the pointer beyond a single call. */
const char* keel_str_value_address(const keel_str_t* s);

/* Arbitrary bytes. An invalid span or allocation failure traps. */
keel_german_bytes_t keel_gbytes_from(const uint8_t* data, size_t len);
keel_german_bytes_t keel_gbytes_evacuate(keel_german_bytes_t b, keel_chunk_mgr_t* dst_island);
size_t keel_gbytes_len(keel_german_bytes_t b);
const uint8_t* keel_gbytes_data(const keel_german_bytes_t* b);

/* A cold error owns a packet independent of all memory scopes. Context and
 * fields return immutable views of the same packet. Free the packet exactly
 * once through any view after the last use of every view and borrowed string.
 * Concurrent rendering and pinning require a live packet. Serialize edits and release. */
typedef int64_t keel_cold_err_t;
keel_cold_err_t keel_cold_err_new(const char* code, const char* msg, uint32_t site_id);
keel_cold_err_t keel_cold_err_from_report(const char* code, const char* msg, const char* context, uint32_t site_id);
keel_cold_err_t keel_cold_err_context(keel_cold_err_t h, const char* code, const char* msg, uint32_t site_id);
/* On success, preserves each nonzero child view in order and transfers its
 * packet once. An OUT_OF_MEMORY result releases the children instead. */
keel_cold_err_t keel_cold_err_aggregate(const char* code, const char* msg, uint32_t site_id,
                                       const keel_cold_err_t* children, size_t count);
keel_cold_err_t keel_cold_err_with_field(keel_cold_err_t h, const char* key, const char* val, bool opaque);
bool keel_cold_err_same_packet(keel_cold_err_t left, keel_cold_err_t right);
/* An armed compiler guard pins the packet while an enrichment expression may
 * aggregate views of it. Child cleanup cannot free a pinned packet; the
 * guard's unpin-and-destroy cleanup releases it once the pin count is zero.
 * Aggregation transfers pins with storage; consumed handles resolve to the
 * owning aggregate for pinning, allocation, packet comparison and release. */
bool keel_cold_err_packet_pinned(keel_cold_err_t h);
bool keel_cold_err_pin_packet(keel_cold_err_t h);
void keel_cold_err_unpin_packet(keel_cold_err_t h);
const char* keel_cold_err_code(keel_cold_err_t h);
const char* keel_cold_err_message(keel_cold_err_t h);
const char* keel_cold_err_root_code(keel_cold_err_t h);
const char* keel_cold_err_root_message(keel_cold_err_t h);
int64_t keel_cold_err_depth(keel_cold_err_t h);
uint8_t keel_cold_err_status(keel_cold_err_t h);
keel_cold_err_t keel_cold_err_set_status(keel_cold_err_t h, uint8_t status);
/* The scope links owned views before publishing the group. Grouping consumes
 * the list and releases it if aggregation traps. */
keel_cold_err_t keel_cold_err_next_cause(keel_cold_err_t h);
void keel_cold_err_link_cause(keel_cold_err_t previous, keel_cold_err_t next);
keel_cold_err_t keel_cold_err_group(keel_cold_err_t causes);
/* Counts the children of the aggregate, including through context views. */
int64_t keel_cold_err_cause_count(keel_cold_err_t h);
bool keel_cold_err_has_code(keel_cold_err_t h, const char* code);
/* Borrowed preorder cursors, valid while h owns the tree. The first frame has
 * depth zero. Add each frame's step to obtain the next frame's depth. */
typedef int64_t keel_cold_err_cursor_t;
keel_cold_err_cursor_t keel_cold_err_first_frame(keel_cold_err_t h);
keel_cold_err_cursor_t keel_cold_err_next_frame(keel_cold_err_t h, keel_cold_err_cursor_t cursor);
int64_t keel_cold_err_frame_step(keel_cold_err_cursor_t cursor);
const char* keel_cold_err_frame_code(keel_cold_err_cursor_t cursor);
const char* keel_cold_err_frame_message(keel_cold_err_cursor_t cursor);
uint32_t keel_cold_err_frame_site_id(keel_cold_err_cursor_t cursor);
const char* keel_cold_err_format_chain(keel_cold_err_t h);
const char* keel_cold_err_format_json(keel_cold_err_t h);
/* Frees the packet unless a guard still pins it. */
void keel_cold_err_free(keel_cold_err_t h);
int64_t keel_cold_err_live_count(void);

/* A scoped buffer and its string storage belong to the arena active at
 * creation. Outside a scope, release the buffer with keel_buf_free.
 * The string view is NUL-terminated and may change when the buffer is edited. */
int64_t keel_buf_new(void);
/* Create (h == 0) or grow a dedicated std.fmt.Buf sink. On failure return
 * zero and leave the old handle intact. Release with keel_buf_free. */
int64_t keel_buf_text_reserve(int64_t h, int64_t total);
void keel_buf_push_byte(int64_t h, int64_t ch);
void keel_buf_push_str(int64_t h, const char* s);
/* Borrow text through end bytes, without requiring a terminator. */
void keel_buf_push_text_slice(int64_t h, const char* text, int64_t start, int64_t end);
/* The address is valid until the next buffer write or free. */
int64_t keel_buf_data_address(int64_t h);
/* Reserve aligned caller storage immediately before the buffer handle.
 * Free with the same prefix size. */
int64_t keel_buf_new_with_prefix(int64_t bytes);
void keel_buf_free_with_prefix(int64_t h, int64_t bytes);
int64_t keel_buf_capacity(int64_t h);
void keel_buf_reset(int64_t h);
/* Consume validated UTF-8 bytes and store the String value in buffer storage.
 * The returned address is valid until the next write or free. */
int64_t keel_buf_take_text_value(int64_t h);
/* Borrow a keel_str_t at value_address for the duration of this append. */
void keel_buf_push_json_quoted(int64_t h, int64_t value_address, bool key);
/* Finish once into a prefix String slot, then reset or free before reuse. */
int64_t keel_json_buf_new(int64_t prefix);
void keel_json_buf_finish(int64_t h, int64_t slot);
void keel_json_buf_reset(int64_t h);
/* prefix must be the first special byte offset, the length, or -1 to scan. */
void keel_buf_push_json_scanned(int64_t h, int64_t value_address, bool key, int64_t prefix);
int64_t keel_json_scan_unescaped(int64_t address, int64_t len);
/* Scan UTF-8 JSON content through the first quote or backslash.
 * Return -1 at EOF or -2 for invalid content. */
int64_t keel_json_scan_string_run(int64_t address, int64_t size, int64_t pos);
void keel_buf_push_span(int64_t h, const uint8_t* s, size_t n);
int64_t keel_buf_push_text_value(int64_t h, const keel_str_t* s);
void keel_buf_view_text(keel_str_t* out, int64_t h);
bool keel_buf_snapshot_text(keel_str_t* out, int64_t h);
size_t keel_buf_byte_len(int64_t h);
void keel_json_push_integer(int64_t h, uint64_t bits, bool negative);
void keel_buf_push_i64(int64_t h, int64_t v);
int keel_format_snprintf(char* output, size_t capacity, const char* format, ...);
#if !defined(KEEL_WASM_MINIMAL)
/* Status-returning bootstrap variants return -1 on an injected failure. */
int64_t keel_buf_push_byte_r(int64_t h, int64_t ch);
int64_t keel_buf_push_str_r(int64_t h, const char* s);
int64_t keel_buf_push_i64_r(int64_t h, int64_t v);
#endif
const char* keel_buf_as_str(int64_t h);
/* Copy the buffer's current contents into an arena-aware NUL-terminated
 * string. Outside a scoped arena the caller owns the returned bytes. */
const char* keel_buf_take_str(int64_t h);
void keel_buf_free(int64_t h);

/* O(1) bounds-checked byte load without an implicit strlen. */
int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx);

/* Typed-buffer clients snapshot a version for read iteration and pin storage
 * around callbacks with a mutable element view. Raw writes through the legacy
 * data pointer are the client's responsibility. */
uint32_t keel_typed_buf_version(int64_t handle);
void keel_typed_buf_check_version(int64_t handle, uint32_t expected);
/* Reject alias writes before touching elements; does not allocate or suspend. */
void keel_typed_buf_check_unpinned(int64_t handle);
void keel_typed_buf_iter_begin(int64_t handle);
void keel_typed_buf_iter_end(int64_t handle);

#ifdef __cplusplus
}
#endif
