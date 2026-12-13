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

static size_t json_plain_prefix(const uint8_t* text, size_t len, bool ascii_only) {
    size_t pos = 0;
#if !defined(KEEL_WASM_MINIMAL)
    const uint64_t ones = UINT64_C(0x0101010101010101);
    const uint64_t high = UINT64_C(0x8080808080808080);
    while (len - pos >= sizeof(uint64_t)) {
        uint64_t word;
        memcpy(&word, text + pos, sizeof(word));
        const uint64_t quotes = word ^ ('"' * ones);
        const uint64_t escapes = word ^ ('\\' * ones);
        /* Stop if any byte is below 0x20, a quote, or a backslash. */
        const uint64_t stop = ((word - 0x20 * ones) & ~word)
                            | ((quotes - ones) & ~quotes)
                            | ((escapes - ones) & ~escapes);
        if ((stop | (ascii_only ? word : 0)) & high) break;
        pos += sizeof(word);
    }
#endif
    while (pos < len) {
        const uint8_t byte = text[pos];
        if (byte < 0x20 || byte == '"' || byte == '\\' || (ascii_only && byte >= 0x80)) break;
        ++pos;
    }
    return pos;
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

KEEL_WASM_ABI void keel_buf_push_json_quoted(int64_t h, int64_t value_address, bool key) {
    static const char hex[] = "0123456789ABCDEF";
    const keel_str_t* value = (const keel_str_t*)(intptr_t)value_address;
    const uint8_t* text = keel_str_data(value);
#if defined(KEEL_WASM_MINIMAL)
    /* Share the core byte writer. The String value is still read in place. */
    const size_t len = keel_str_len(*value);
    keel_buf_push_byte(h, '"');
    for (size_t i = 0; i < len; ++i) {
        const uint8_t byte = text[i];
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
    size_t plain = json_plain_prefix(text, len, false);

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
