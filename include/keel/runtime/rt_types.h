#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// 24-byte SSO + ARC immutable String / Bytes
typedef struct {
    union {
        struct {
            uint8_t buf[23];
            uint8_t meta;  // bit 7 = 0 (SSO), bits 0..6 = len (<=22)
        } sso;
        struct {
            const uint8_t* ptr;   // points into ARC buffer (supports O(1) slice)
            void* arc_owner;      // atomic refcount header
            uint32_t len;
            uint8_t pad[3];
            uint8_t meta;         // bit 7 = 1 (ARC)
        } arc;
    } u;
} keel_str_t;

bool keel_utf8_validate(const uint8_t* data, size_t len);
keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok);
/* Retain and slice require a live caller-owned or borrowed reference. Retained
 * strings and slices own independent references to immutable bytes and may be
 * passed to another execution through a synchronized handoff. */
keel_str_t keel_str_retain(keel_str_t s);
void keel_str_release(keel_str_t s);
size_t keel_str_len(keel_str_t s);
const uint8_t* keel_str_data(const keel_str_t* s);
keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok);
bool keel_str_eq(keel_str_t a, keel_str_t b);

/* A scoped buffer and its string storage belong to the arena active at
 * creation. Outside a scope, release the buffer with keel_buf_free.
 * The string view is NUL-terminated and may change when the buffer is edited. */
int64_t keel_buf_new(void);
void keel_buf_push_byte(int64_t h, int64_t ch);
void keel_buf_push_str(int64_t h, const char* s);
void keel_buf_push_i64(int64_t h, int64_t v);
const char* keel_buf_as_str(int64_t h);
/* Copy the buffer's current contents into an arena-aware NUL-terminated
 * string. Outside a scoped arena the caller owns the returned bytes. */
const char* keel_buf_take_str(int64_t h);
void keel_buf_free(int64_t h);
int64_t keel_buf_clear(int64_t h);

/* O(1) bounds-checked byte load without an implicit strlen. */
int64_t keel_str_byte_at_known(const char* s, int64_t len, int64_t idx);

// Managed Vec[i64] with iterator read-borrow guard
typedef struct {
    int64_t* data;
    size_t len;
    size_t cap;
    int32_t iter_borrows;
} keel_vec_i64_t;

void keel_vec_i64_init(keel_vec_i64_t* v);
void keel_vec_i64_free(keel_vec_i64_t* v);
bool keel_vec_i64_try_reserve(keel_vec_i64_t* v, size_t extra);
bool keel_vec_i64_push(keel_vec_i64_t* v, int64_t val);
void keel_vec_i64_iter_begin(keel_vec_i64_t* v);
void keel_vec_i64_iter_end(keel_vec_i64_t* v);

// @derive(copy_from) cycle detection helper
bool keel_copy_visit_enter(const void* ptr);
void keel_copy_visit_leave(const void* ptr);


// Open-addressing Map[i64, i64] with per-domain RNG hash seed (anti-HashDoS & deterministic replay)
typedef struct {
    int64_t* keys;
    int64_t* vals;
    uint8_t* states;  // 0 = empty, 1 = occupied, 2 = tombstone
    size_t cap;
    size_t len;
    uint64_t seed;
    int32_t iter_borrows;
} keel_map_i64_t;

void keel_map_i64_init(keel_map_i64_t* m, uint64_t rng_seed);
void keel_map_i64_free(keel_map_i64_t* m);
bool keel_map_i64_put(keel_map_i64_t* m, int64_t key, int64_t val);
bool keel_map_i64_get(const keel_map_i64_t* m, int64_t key, int64_t* out);
bool keel_map_i64_remove(keel_map_i64_t* m, int64_t key);

// Open-addressing Set[i64]
typedef struct {
    keel_map_i64_t inner;
} keel_set_i64_t;

void keel_set_i64_init(keel_set_i64_t* s, uint64_t rng_seed);
void keel_set_i64_free(keel_set_i64_t* s);
bool keel_set_i64_insert(keel_set_i64_t* s, int64_t key);
bool keel_set_i64_contains(const keel_set_i64_t* s, int64_t key);

// Zero-heap stack FixedVec[i64, 64] for @no_alloc paths
#define KEEL_FIXED_VEC_MAX 64
typedef struct {
    int64_t data[KEEL_FIXED_VEC_MAX];
    size_t len;
    size_t cap;
} keel_fixed_vec_i64_t;

void keel_fixed_vec_i64_init(keel_fixed_vec_i64_t* v, size_t cap);
bool keel_fixed_vec_i64_try_push(keel_fixed_vec_i64_t* v, int64_t val);
bool keel_fixed_vec_i64_pop(keel_fixed_vec_i64_t* v, int64_t* out);

#ifdef __cplusplus
}
#endif
