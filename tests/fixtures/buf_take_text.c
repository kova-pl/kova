// Native ABI regression for std.fmt.Buf. Run with AddressSanitizer enabled.
#include "keel/runtime/rt_types.h"
#include <assert.h>
#include <string.h>

extern int64_t keel_rt_audit_live_handles(void);

int main(void) {
    const int64_t before = keel_rt_audit_live_handles();
    uint8_t bytes[4096];
    memset(bytes, 'x', sizeof bytes);
    bytes[2] = 0;
    const size_t lengths[] = {0, 1, KEEL_STR_INLINE_CAP, KEEL_STR_INLINE_CAP + 1, sizeof bytes};
    for (size_t i = 0; i < sizeof lengths / sizeof *lengths; ++i) {
        size_t n = lengths[i];
        int64_t h = keel_buf_text_reserve(0, 1);
        assert(h);
        keel_buf_push_span(h, bytes, n);
        const uint8_t* data = (const uint8_t*)(uintptr_t)keel_buf_data_address(h);
        keel_str_t text = *(keel_str_t*)(uintptr_t)keel_buf_take_text_value(h);
        if (n > KEEL_STR_INLINE_CAP) assert(keel_str_data(&text) == data);
        assert(keel_buf_byte_len(h) == 0);
        keel_buf_free(h);
        assert(keel_str_len(text) == n);
        assert(memcmp(keel_str_data(&text), bytes, n) == 0);
        assert(keel_rt_audit_live_handles() == before);
    }
    return 0;
}
