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
keel_str_t keel_str_retain(keel_str_t s);
void keel_str_release(keel_str_t s);
size_t keel_str_len(keel_str_t s);
const uint8_t* keel_str_data(const keel_str_t* s);
keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok);
bool keel_str_eq(keel_str_t a, keel_str_t b);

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

#ifdef __cplusplus
}
#endif
