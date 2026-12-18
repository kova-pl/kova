static char json_escape(uint8_t byte) {
    switch (byte) {
        case '"': case '\\': return (char)byte;
        case '\b': return 'b';
        case '\f': return 'f';
        case '\n': return 'n';
        case '\r': return 'r';
        case '\t': return 't';
        default: return 0;
    }
}

#if defined(__aarch64__) && !defined(__wasm__)
#include <arm_neon.h>
#elif (defined(__x86_64__) || defined(_M_X64)) && !defined(__wasm__)
#include <emmintrin.h>
#endif

static size_t json_plain_prefix(const uint8_t* text, size_t len, bool ascii_only) {
    size_t pos = 0;
#if defined(__aarch64__) && !defined(__wasm__)
    while (len - pos >= 16) {
        uint8x16_t bytes = vld1q_u8(text + pos);
        uint8x16_t stop = vorrq_u8(vcltq_u8(bytes, vdupq_n_u8(32)),
            vorrq_u8(vceqq_u8(bytes, vdupq_n_u8(34)), vceqq_u8(bytes, vdupq_n_u8(92))));
        if (ascii_only) stop = vorrq_u8(stop, bytes);
        if (vmaxvq_u8(stop) >= 128) break;
        pos += 16;
    }
#elif (defined(__x86_64__) || defined(_M_X64)) && !defined(__wasm__)
    while (len - pos >= 16) {
        __m128i bytes = _mm_loadu_si128((const __m128i*)(text + pos));
        __m128i controls = _mm_cmpeq_epi8(_mm_min_epu8(bytes, _mm_set1_epi8(31)), bytes);
        __m128i stop = _mm_or_si128(controls, _mm_or_si128(
            _mm_cmpeq_epi8(bytes, _mm_set1_epi8(34)), _mm_cmpeq_epi8(bytes, _mm_set1_epi8(92))));
        if (_mm_movemask_epi8(ascii_only ? _mm_or_si128(stop, bytes) : stop)) break;
        pos += 16;
    }
#endif
    const uint64_t ones = UINT64_C(0x0101010101010101);
    const uint64_t high = UINT64_C(0x8080808080808080);
    while (len - pos >= sizeof(uint64_t)) {
        uint64_t word;
#if defined(__wasm__)
        __builtin_memcpy(&word, text + pos, sizeof(word));
#else
        memcpy(&word, text + pos, sizeof(word));
#endif
        const uint64_t quotes = word ^ ('"' * ones);
        const uint64_t escapes = word ^ ('\\' * ones);
        /* Stop if any byte is below 0x20, a quote, or a backslash. */
        const uint64_t stop = ((word - 0x20 * ones) & ~word)
                            | ((quotes - ones) & ~quotes)
                            | ((escapes - ones) & ~escapes);
        if ((stop | (ascii_only ? word : 0)) & high) break;
        pos += sizeof(word);
    }
    while (pos < len) {
        const uint8_t byte = text[pos];
        if (byte < 0x20 || byte == '"' || byte == '\\' || (ascii_only && byte >= 0x80)) break;
        ++pos;
    }
    return pos;
}

KEEL_WASM_ABI int64_t keel_json_scan_unescaped(int64_t address, int64_t len) {
    if (len < 0 || (uint64_t)len > SIZE_MAX || (!address && len)) return -1;
    return (int64_t)json_plain_prefix((const uint8_t*)(intptr_t)address, (size_t)len, false);
}

KEEL_WASM_ABI int64_t keel_json_scan_string_run(int64_t address, int64_t size, int64_t pos) {
    if (pos < 0 || size < 0 || (uint64_t)size > SIZE_MAX || (!address && size)) return -2;
    if (pos >= size) return -1;
    const uint8_t* text = (const uint8_t*)(intptr_t)address;
    const size_t count = (size_t)(size - pos);
    const uint8_t* start = text + (size_t)pos;
#if defined(KEEL_WASM_MINIMAL)
    size_t len = json_plain_prefix(start, count, false);
    if (!keel_utf8_validate(start, len)) return -2;
#else
    size_t len = json_plain_prefix(start, count, true);
    if (len < count && start[len] >= 0x80) {
        size_t remaining = json_plain_prefix(start + len, count - len, false);
        if (!keel_utf8_validate(start + len, remaining)) return -2;
        len += remaining;
    }
#endif
    if (len == count) return -1;
    if (start[len] < 0x20) return -2;
    return pos + (int64_t)len;
}

KEEL_WASM_ABI void keel_buf_push_json_scanned(int64_t h, int64_t value_address, bool key, int64_t prefix) {
    static const char hex[] = "0123456789ABCDEF";
    const keel_str_t* value = (const keel_str_t*)(intptr_t)value_address;
    const uint8_t* text = keel_str_data(value);
#if defined(KEEL_WASM_MINIMAL)
    /* Share the core byte writer. The String value is still read in place. */
    const size_t len = keel_str_len(*value);
    keel_buf_push_byte(h, '"');
    size_t i = 0;
    while (i < len) {
        size_t run = i == 0 && (uint64_t)prefix <= len ? (size_t)prefix
            : json_plain_prefix(text + i, len - i, false);
        keel_buf_push_span(h, text + i, run);
        i += run;
        if (i == len) break;
        const uint8_t byte = text[i++];
        const char escaped = json_escape(byte);
        if (escaped || byte < 0x20) {
            keel_buf_push_byte(h, '\\');
            if (!escaped) {
                keel_buf_push_str(h, "u00");
                keel_buf_push_byte(h, hex[byte >> 4]);
                keel_buf_push_byte(h, hex[byte & 15]);
                continue;
            }
        }
        keel_buf_push_byte(h, escaped ? escaped : byte);
    }
    keel_buf_push_byte(h, '"');
    if (key) keel_buf_push_byte(h, ':');
#else
    const size_t len = text_length(value);
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    size_t plain = (uint64_t)prefix <= len ? (size_t)prefix : json_plain_prefix(text, len, false);

    uint64_t needed = (uint64_t)len + 2 + key;
    for (size_t i = plain; i < len;) {
        needed += json_escape(text[i++]) ? 1 : 5;
        i += json_plain_prefix(text + i, len - i, false);
    }
    if (needed > SIZE_MAX) {
        keel_trap(KEEL_RT_TRAP_TEXT("out of memory escaping JSON string"));
        return;
    }
    if (needed >= b->cap - b->len) {
        uintptr_t offset = (uintptr_t)text - (uintptr_t)b->data;
        if (!keel_buf_ensure(b, (size_t)needed)) return;
        if (offset < b->len) text = (const uint8_t*)b->data + offset;
    }

    char* out = b->data + b->len;
    *out++ = '"';
    if (plain) {
        memcpy(out, text, plain);
        out += plain;
    }
    for (size_t i = plain; i < len;) {
        const uint8_t byte = text[i++];
        const char escaped = json_escape(byte);
        if (escaped) {
            *out++ = '\\';
            *out++ = escaped;
        } else {
            memcpy(out, "\\u00", 4);
            out += 4;
            *out++ = hex[byte >> 4];
            *out++ = hex[byte & 15];
        }
        const size_t run = json_plain_prefix(text + i, len - i, false);
        memcpy(out, text + i, run);
        out += run;
        i += run;
    }
    *out++ = '"';
    if (key) *out++ = ':';
    *out = '\0';
    b->len += (size_t)needed;
#endif
}

KEEL_WASM_ABI void keel_buf_push_json_quoted(int64_t h, int64_t value_address, bool key) {
    keel_buf_push_json_scanned(h, value_address, key, -1);
}

// Both pointers are borrowed through the call. Compare counted bytes so
// escaped keys containing NUL compare exactly like ordinary field names.
KEEL_WASM_ABI bool keel_json_key_equal(const char* source, int64_t start, const char* expected, int64_t size) {
#if defined(__wasm__)
    return !size || __builtin_memcmp(source + start, expected, (size_t)size) == 0;
#else
    return !size || memcmp(source + start, expected, (size_t)size) == 0;
#endif
}

// Two decimal digits per division, then one contiguous append. Unsigned
// subtraction also handles the magnitude of INT64_MIN.
KEEL_WASM_ABI void keel_json_push_integer(int64_t h, uint64_t bits, bool negative) {
    static const char pairs[] =
        "0001020304050607080910111213141516171819"
        "2021222324252627282930313233343536373839"
        "4041424344454647484950515253545556575859"
        "6061626364656667686970717273747576777879"
        "8081828384858687888990919293949596979899";
    uint8_t scratch[24];
    uint8_t* end = scratch + sizeof(scratch);
    uint8_t* out = end;
    uint64_t n = negative ? 0 - bits : bits;
    while (n >= 100) {
        unsigned offset = 2 * (unsigned)(n % 100);
        *--out = pairs[offset + 1];
        *--out = pairs[offset];
        n /= 100;
    }
    *--out = pairs[2 * n + 1];
    if (n >= 10) *--out = pairs[2 * n];
    if (negative) *--out = '-';
    keel_buf_push_span(h, out, (size_t)(end - out));
}

KEEL_WASM_ABI int64_t keel_json_buf_new(int64_t prefix) {
#if defined(KEEL_WASM_MINIMAL)
    return keel_buf_new_with_prefix(prefix);
#else
    const size_t cap = 128;
    if (prefix < 0 || prefix % _Alignof(keel_str_t) ||
        (uint64_t)prefix > SIZE_MAX - sizeof(keel_c_strbuf_t) - cap) return 0;
    keel_chunk_mgr_t* arena = keel_mem_scoped_arena();
    if (arena) {
        size_t bytes = (size_t)prefix + sizeof(keel_c_strbuf_t) + cap;
        char* storage = keel_mem_scoped_alloc(arena, bytes, 16);
        if (!storage) return 0;
        keel_c_strbuf_t* b = (keel_c_strbuf_t*)(storage + prefix);
        *b = (keel_c_strbuf_t){.arena = arena, .data = (char*)(b + 1), .cap = cap};
        b->data[0] = 0;
        return (int64_t)(uintptr_t)b;
    }
    int64_t h = keel_buf_new_with_prefix(prefix);
    if (h && !keel_buf_ensure((keel_c_strbuf_t*)(uintptr_t)h, cap - 1)) {
        keel_buf_free_with_prefix(h, prefix);
        return 0;
    }
    return h;
#endif
}

// A scoped result can retain the allocation itself. The writer must reset
// before writing again. Heap and Wasm buffers retain their reusable storage.
KEEL_WASM_ABI void keel_json_buf_finish(int64_t h, int64_t slot) {
    keel_str_t* result = (keel_str_t*)(uintptr_t)slot;
#if defined(KEEL_WASM_MINIMAL)
    *result = *(const keel_str_t*)(uintptr_t)keel_buf_take_text_value(h);
#else
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (b->arena && b->arena == keel_mem_scoped_arena() &&
        b->len > KEEL_STR_INLINE_CAP && b->len <= UINT32_MAX) {
        *result = text_view((const uint8_t*)b->data, (uint32_t)b->len, b->arena, KEEL_STR_TAG_ISLAND);
        b->data = NULL;
    } else {
        keel_str_value_copy(result, (const uint8_t*)b->data, b->len, false);
    }
#endif
}

KEEL_WASM_ABI void keel_json_buf_reset(int64_t h) {
#if !defined(KEEL_WASM_MINIMAL)
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (!b->data) {
        b->data = keel_mem_scoped_alloc(b->arena, b->cap, 16);
        if (!b->data) keel_trap(KEEL_RT_TRAP_TEXT("out of memory resetting JSON buffer"));
    }
#endif
    keel_buf_reset(h);
}
