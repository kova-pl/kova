#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define KEEL_HTTP_HEAD_LIMIT 32768
#define KEEL_HTTP_TOKEN_CHARS "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'*+-.^_`|~"

static inline bool keel_http_status_without_body(int64_t status) {
    return status < 200 || status == 204 || status == 205 || status == 304;
}

static inline bool keel_http_field_is(const char* name, size_t size, const char* lower) {
    for (size_t i = 0; i < size; ++i) {
        if (!lower[i]) return false;
        unsigned char c = (unsigned char)name[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != (unsigned char)lower[i]) return false;
    }
    return lower[size] == '\0';
}

static inline bool keel_http_field_value(const char* value, size_t size) {
    for (size_t i = 0; i < size; ++i) {
        unsigned char c = (unsigned char)value[i];
        if ((c < 32 && c != '\t') || c == 127) return false;
    }
    return true;
}

size_t keel_http_build_response_head(char* data, size_t capacity, int64_t status,
                                     const char* reason, const char* content_type,
                                     size_t body_length, bool include_length,
                                     const char* extra_headers, const char* allow, bool keep_alive);
