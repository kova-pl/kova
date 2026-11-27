#define KEEL_RT_WASM_INTERNAL
#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_wasm.h"

#include <float.h>

#define WASI_IMPORT(module, name) __attribute__((import_module(module), import_name(name)))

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
    if (value != value) keel_println("nan");
    else if (value > DBL_MAX) keel_println("inf");
    else if (value < -DBL_MAX) keel_println("-inf");
    else keel_println(keel_json_format_f64(value, (int64_t)(uintptr_t)buffer));
}
