#include "keel/runtime/rt_collections.h"
#include "keel/runtime/rt_mem.h"

#include <stdlib.h>
#include <string.h>

typedef struct {
    char* ptr;
    size_t len;
    size_t cap;
} bytes_t;

static bytes_t* bytes(int64_t handle) {
    return (bytes_t*)(intptr_t)handle;
}

static size_t byte_limit(void) {
    return SIZE_MAX < INT64_MAX ? SIZE_MAX : (size_t)INT64_MAX;
}

int64_t keel_bytes_create(int64_t capacity) {
    if (capacity < 0 || (uint64_t)capacity > byte_limit()) return 0;
    bytes_t* buffer = calloc(1, sizeof(*buffer));
    if (!buffer) return 0;
    if (capacity != 0) {
        buffer->ptr = malloc((size_t)capacity);
        if (!buffer->ptr) {
            free(buffer);
            return 0;
        }
        buffer->cap = (size_t)capacity;
    }
    return (int64_t)(intptr_t)buffer;
}

void keel_bytes_destroy(int64_t handle) {
    bytes_t* buffer = bytes(handle);
    if (!buffer) return;
    free(buffer->ptr);
    free(buffer);
}

int64_t keel_bytes_len(int64_t handle) { return (int64_t)bytes(handle)->len; }

int64_t keel_bytes_capacity(int64_t handle) { return (int64_t)bytes(handle)->cap; }

char* keel_bytes_data(int64_t handle) { return bytes(handle)->ptr; }

void keel_bytes_commit(int64_t handle, int64_t length) {
    bytes_t* buffer = bytes(handle);
    if (length < 0 || (uint64_t)length > buffer->cap) abort();
    buffer->len = (size_t)length;
}

static bool bytes_reserve(bytes_t* buffer, size_t extra) {
    const size_t limit = byte_limit();
    if (extra > limit - buffer->len) return false;
    size_t needed = buffer->len + extra;
    if (needed <= buffer->cap) return true;

    size_t capacity = buffer->cap < 8 ? 8 : buffer->cap;
    if (capacity <= limit / 2) capacity *= 2;
    if (capacity < needed) capacity = needed;
    char* data = realloc(buffer->ptr, capacity);
    if (!data) return false;
    buffer->ptr = data;
    buffer->cap = capacity;
    return true;
}

static int64_t bytes_copy(const char* data, size_t length) {
    if (length > byte_limit()) return 0;
    int64_t handle = keel_bytes_create((int64_t)length);
    if (handle && length) {
        memcpy(bytes(handle)->ptr, data, length);
        bytes(handle)->len = length;
    }
    return handle;
}

int64_t keel_bytes_from_str(const char* text) {
    return text ? bytes_copy(text, strlen(text)) : 0;
}

int32_t keel_bytes_push(int64_t handle, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (byte < 0 || byte > UINT8_MAX || !bytes_reserve(buffer, 1)) return 0;
    ((unsigned char*)buffer->ptr)[buffer->len++] = (unsigned char)byte;
    return 1;
}

int32_t keel_bytes_append(int64_t handle, int64_t source) {
    bytes_t* buffer = bytes(handle);
    const bytes_t* input = bytes(source);
    if (!input->len) return 1;
    if (!bytes_reserve(buffer, input->len)) return 0;
    /* This also handles self-append. The source pointer is read after reserve
     * and the initialized source and destination ranges are adjacent. */
    memcpy(buffer->ptr + buffer->len, input->ptr, input->len);
    buffer->len += input->len;
    return 1;
}

int32_t keel_bytes_append_str(int64_t handle, const char* text) {
    if (!text) return 0;
    bytes_t* buffer = bytes(handle);
    size_t length = strlen(text);
    if (!length) return 1;
    if (!bytes_reserve(buffer, length)) return 0;
    memcpy(buffer->ptr + buffer->len, text, length);
    buffer->len += length;
    return 1;
}

int64_t keel_bytes_at(int64_t handle, int64_t index) {
    const bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= buffer->len) return -1;
    return ((const unsigned char*)buffer->ptr)[index];
}

int32_t keel_bytes_set(int64_t handle, int64_t index, int64_t byte) {
    bytes_t* buffer = bytes(handle);
    if (index < 0 || (uint64_t)index >= buffer->len || byte < 0 || byte > UINT8_MAX) return 0;
    ((unsigned char*)buffer->ptr)[index] = (unsigned char)byte;
    return 1;
}

int64_t keel_bytes_slice(int64_t handle, int64_t start, int64_t end) {
    const bytes_t* buffer = bytes(handle);
    if (start < 0 || end < start || (uint64_t)end > buffer->len) return 0;
    if (start == end) return keel_bytes_create(0);
    return bytes_copy(buffer->ptr + start, (size_t)(end - start));
}

int32_t keel_bytes_eq(int64_t left, int64_t right) {
    const bytes_t* a = bytes(left);
    const bytes_t* b = bytes(right);
    return a->len == b->len && (!a->len || memcmp(a->ptr, b->ptr, a->len) == 0);
}

int32_t keel_bytes_valid_text(int64_t handle) {
    const bytes_t* buffer = bytes(handle);
    const unsigned char* data = (const unsigned char*)buffer->ptr;
    for (size_t i = 0; i < buffer->len;) {
        unsigned char lead = data[i++];
        if (lead == 0) return 0;
        if (lead < 0x80) continue;
        size_t tail;
        unsigned char low = 0x80;
        unsigned char high = 0xbf;
        if (lead >= 0xc2 && lead <= 0xdf) {
            tail = 1;
        } else if (lead >= 0xe0 && lead <= 0xef) {
            tail = 2;
            if (lead == 0xe0) low = 0xa0;  /* Exclude overlong encodings. */
            if (lead == 0xed) high = 0x9f; /* Exclude surrogates. */
        } else if (lead >= 0xf0 && lead <= 0xf4) {
            tail = 3;
            if (lead == 0xf0) low = 0x90;
            if (lead == 0xf4) high = 0x8f; /* Stop at U+10FFFF. */
        } else {
            return 0;
        }
        if (tail > buffer->len - i || data[i] < low || data[i] > high) return 0;
        ++i;
        while (--tail) {
            if ((data[i++] & 0xc0) != 0x80) return 0;
        }
    }
    return 1;
}

const char* keel_bytes_to_str(int64_t handle) {
    if (!keel_bytes_valid_text(handle)) return NULL;
    const bytes_t* buffer = bytes(handle);
    if (!buffer->len) return "";
    if (buffer->len == SIZE_MAX) return NULL;
    char* text = keel_rt_alloc_cstr(buffer->len);
    if (!text) return NULL;
    memcpy(text, buffer->ptr, buffer->len);
    text[buffer->len] = '\0';
    return text;
}

int32_t keel_bytes_has_text(const char* text) { return text != NULL; }
