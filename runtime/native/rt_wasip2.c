#define KEEL_RT_WASM_INTERNAL
#include "kova/runtime/rt_collections.h"
#include "kova/runtime/rt_types.h"
#include "kova/runtime/rt_wasm.h"
#include "log_export.h"

#define WASI_IMPORT(module, name) __attribute__((import_module(module), import_name(name)))

WASI_IMPORT("wasi:clocks/monotonic-clock@0.2.0", "now")
uint64_t wasi_monotonic_now(void);

typedef struct {
    uint64_t seconds;
    uint32_t nanoseconds;
} wasi_datetime_t;
_Static_assert(offsetof(wasi_datetime_t, nanoseconds) == 8 && _Alignof(wasi_datetime_t) == 8,
               "canonical ABI datetime layout");

WASI_IMPORT("wasi:clocks/wall-clock@0.2.0", "now")
void wasi_wall_now(wasi_datetime_t* result);

typedef struct {
    uint32_t address;
    uint32_t length;
} wasi_byte_list_t;
_Static_assert(sizeof(wasi_byte_list_t) == 8 && offsetof(wasi_byte_list_t, length) == 4,
               "canonical ABI list layout");

WASI_IMPORT("wasi:random/random@0.2.0", "get-random-bytes")
void wasi_get_random_bytes(uint64_t count, wasi_byte_list_t* result);

uint64_t keel_monotonic_now_ns(void) { return wasi_monotonic_now(); }

int64_t keel_wall_now_ns(void) {
    const uint64_t nanos_per_second = UINT64_C(1000000000);
    wasi_datetime_t now;
    wasi_wall_now(&now);
    if (now.seconds > (INT64_MAX - now.nanoseconds) / nanos_per_second) return INT64_MAX;
    return (int64_t)(now.seconds * nanos_per_second + now.nanoseconds);
}

typedef struct {
    void* bytes;
    size_t capacity;
} random_scratch_t;

/* The synchronous random import lowers its list<u8> via cabi_realloc. */
static const random_scratch_t* random_scratch;

/* Canonical ABI list storage comes from the same heap as the Keel runtime. */
KEEL_WASM_HOST_EXPORT(cabi_realloc)
void* cabi_realloc(void* old, size_t old_size, size_t alignment, size_t new_size) {
    if (alignment == 0 || (alignment & (alignment - 1)) != 0) {
        keel_trap("invalid canonical ABI allocation alignment");
    }
    if (new_size == 0) {
        if (old_size) free(old);
        return (void*)(uintptr_t)alignment; /* aligned sentinel for empty lists */
    }
    if (old_size == new_size) return old;
    if (random_scratch && !old_size && alignment == 1 && new_size <= random_scratch->capacity) {
        void* bytes = random_scratch->bytes;
        random_scratch = NULL;
        return bytes;
    }
    void* bytes = keel_wasm_aligned_alloc(alignment, new_size);
    if (!bytes) keel_trap("canonical ABI allocation failed");
    if (old_size) {
        memcpy(bytes, old, old_size < new_size ? old_size : new_size);
        free(old);
    }
    return bytes;
}

static void wipe_bytes(void* bytes, size_t count) {
    volatile unsigned char* p = bytes;
    while (count--) *p++ = 0;
}

static void wipe_and_free(void* bytes, size_t count) {
    wipe_bytes(bytes, count);
    free(bytes);
}

/* The buffer entry point shares its status ABI with native rt_os_crypto.h. */
enum { KEEL_CRYPTO_INVALID = -1, KEEL_CRYPTO_SYSTEM = -2 };

int32_t keel_crypto_random_bytes(uint8_t* out, size_t len) {
    if (len == 0) return 0;
    if (!out) return KEEL_CRYPTO_INVALID;
    for (size_t offset = 0; offset < len;) {
        const size_t remaining = len - offset;
        const size_t chunk = remaining > 4096 ? 4096 : remaining;
        void* scratch = keel_wasm_aligned_alloc(1, chunk);
        if (!scratch) goto failed;

        const random_scratch_t reservation = {scratch, chunk};
        const random_scratch_t* previous = random_scratch;
        random_scratch = &reservation;
        wasi_byte_list_t random = {0};
        wasi_get_random_bytes(chunk, &random);
        random_scratch = previous;

        void* result = (void*)(uintptr_t)random.address;
        const bool complete = result && random.length == chunk;
        if (complete) memcpy(out + offset, result, chunk);
        if (result && result != scratch && random.length) wipe_and_free(result, random.length);
        wipe_and_free(scratch, chunk);
        if (!complete) goto failed;
        offset += chunk;
    }
    return 0;

failed:
    wipe_bytes(out, len);
    return KEEL_CRYPTO_SYSTEM;
}

int32_t keel_crypto_random_buffer(int64_t out) {
    if (!out) return KEEL_CRYPTO_INVALID;
    uint8_t* bytes = (uint8_t*)keel_bytes_data(out);
    const size_t count = (size_t)keel_bytes_capacity(out);
    const int32_t status = keel_crypto_random_bytes(bytes, count);
    keel_bytes_commit(out, status == 0 ? (int64_t)count : 0);
    return status;
}

WASI_IMPORT("wasi:cli/stdout@0.2.0", "get-stdout")
uint32_t wasi_get_stdout(void);

WASI_IMPORT("wasi:io/streams@0.2.0", "[resource-drop]output-stream")
void wasi_drop_stdout(uint32_t stream);

WASI_IMPORT("wasi:io/error@0.2.0", "[resource-drop]error")
void wasi_drop_error(uint32_t error);

/* Canonical ABI return area for result<_, stream-error>. The nested
 * variant's resource handle is aligned to four bytes. */
typedef struct {
    uint8_t error;
    uint8_t result_padding[3];
    uint8_t kind;
    uint8_t stream_error_padding[3];
    uint32_t resource;
} wasi_write_result_t;

WASI_IMPORT("wasi:io/streams@0.2.0", "[method]output-stream.blocking-write-and-flush")
void wasi_write_stdout(uint32_t stream, const char* contents, size_t length, wasi_write_result_t* result);

static void write_stdout(uint32_t stream, const char* text, size_t length) {
    while (length != 0) {
        const size_t count = length > 4096 ? 4096 : length;
        wasi_write_result_t result;
        wasi_write_stdout(stream, text, count, &result);
        if (result.error) {
            if (!result.kind) wasi_drop_error(result.resource);
            wasi_drop_stdout(stream);
            keel_trap("WASI stdout write failed");
        }
        text += count;
        length -= count;
    }
}

static void print_text(const char* text, bool newline) {
    const uint32_t stream = wasi_get_stdout();
    if (text) write_stdout(stream, text, strlen(text));
    if (newline) write_stdout(stream, "\n", 1);
    wasi_drop_stdout(stream);
}

void keel_println(const char* text) { print_text(text, true); }
void keel_print_str(const char* text) { print_text(text, false); }
void keel_print_bool(bool value) { keel_println(value ? "true" : "false"); }

static char* log_quote_text(char* out, const keel_obs_log_text_t* text) {
    static const char hex[] = "0123456789abcdef";
    *out++ = '"';
    for (size_t i = 0; i < text->len && i < sizeof(text->bytes); ++i) {
        const uint8_t byte = text->bytes[i];
        if (byte < 32 || byte == 127) {
            *out++ = '\\';
            *out++ = 'x';
            *out++ = hex[byte >> 4];
            *out++ = hex[byte & 15];
        } else {
            if (byte == '"' || byte == '\\') *out++ = '\\';
            *out++ = (char)byte;
        }
    }
    if (text->truncated) {
        memcpy(out, "...", 3);
        out += 3;
    }
    *out++ = '"';
    return out;
}

static char* log_write_unsigned(char* out, uint64_t number) {
    char digits[20];
    size_t i = sizeof(digits);
    do {
        digits[--i] = (char)('0' + number % 10);
        number /= 10;
    } while (number);
    const size_t len = sizeof(digits) - i;
    memcpy(out, digits + i, len);
    return out + len;
}

void keel_obs_log_wasi_write(keel_obs_log_record_t record) {
    enum {
        field_capacity = sizeof(record.fields) / sizeof(record.fields[0]),
        quoted_text_capacity = 4 * sizeof(record.message.bytes) + 5,
    };
    const unsigned severity = record.anchor.severity < 4 ? record.anchor.severity : 3;
    // Prefix, message, each escaped key/value pair with a space and '=', and newline.
    char line[4 + sizeof(record.message.bytes) + field_capacity * (2 * quoted_text_capacity + 2) + 1];
    memcpy(line, "[?] ", 4);
    line[1] = "DIWE"[severity];
    char* out = line + 4;
    for (size_t i = 0; i < record.message.len && i < sizeof(record.message.bytes); ++i) {
        const uint8_t byte = record.message.bytes[i];
        *out++ = byte < 32 ? ' ' : (char)byte;
    }
    for (size_t i = 0; i < record.field_count && i < field_capacity; ++i) {
        const keel_obs_log_field_t* field = &record.fields[i];
        *out++ = ' ';
        if (field->key_id) out = log_write_unsigned(out, field->key_id);
        else out = log_quote_text(out, &field->key);
        *out++ = '=';
        if (field->kind == 1) {
            uint64_t magnitude = (uint64_t)field->number;
            if (field->number < 0) {
                *out++ = '-';
                magnitude = 0 - magnitude;
            }
            out = log_write_unsigned(out, magnitude);
        } else if (field->kind == 2) {
            const size_t len = field->number ? 4 : 5;
            memcpy(out, field->number ? "true" : "false", len);
            out += len;
        } else {
            out = log_quote_text(out, &field->text);
        }
    }
    *out++ = '\n';
    const uint32_t stream = wasi_get_stdout();
    write_stdout(stream, line, (size_t)(out - line));
    wasi_drop_stdout(stream);
}

void keel_print_i64(int64_t value) {
    const int64_t buffer = keel_buf_new();
    if (!buffer) keel_trap("WASI print buffer allocation failed");
    keel_buf_push_i64(buffer, value);
    keel_println(keel_buf_as_str(buffer));
    keel_buf_free(buffer);
}

const char* keel_json_format_f64(double value, int64_t address);

void keel_print_f64(double value) {
    char buffer[32];
    keel_println(keel_json_format_f64(value, (int64_t)(uintptr_t)buffer));
}

/* The minimal WASIp2 runtime archive is built from this translation unit.
 * Standalone builds can compile libm as a separate object. */
#if defined(__wasip2__) && defined(KEEL_WASM_MINIMAL)
#include "rt_wasm_math.c"
#endif
