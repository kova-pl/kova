#pragma once

typedef struct {
    char* data;
    size_t len;
    size_t cap;
    void* arena;
} keel_c_strbuf_t;

#if defined(KEEL_WASM_MINIMAL)
#define KEEL_STRBUF_INTERNAL static
#else
#define KEEL_STRBUF_INTERNAL
#endif

KEEL_STRBUF_INTERNAL int64_t keel_strbuf_push_byte(int64_t h, int64_t ch);
KEEL_STRBUF_INTERNAL int64_t keel_strbuf_push_str(int64_t h, const char* s);
KEEL_STRBUF_INTERNAL int64_t keel_strbuf_push_i64(int64_t h, int64_t v);
