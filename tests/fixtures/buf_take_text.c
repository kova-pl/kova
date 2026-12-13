#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_collections.h"
#include <assert.h>
#include <string.h>

static void discarded_buffers(void) {
    static const uint8_t payload[65536] = {42};
    int64_t bytes = keel_rt_audit_live_bytes();
    int64_t handles = keel_rt_audit_live_handles();
    for (int i = 0; i < 512; ++i) {
        int64_t h = keel_buf_text_reserve(0, 32);
        assert(h);
        keel_buf_push_span(h, payload, sizeof payload);
        keel_buf_push_span(h, payload, sizeof payload);
        assert(keel_buf_byte_len(h) == 2 * sizeof payload);
        assert(keel_rt_audit_live_bytes() >= bytes + (int64_t)(2 * sizeof payload));
        keel_rt_audit_oom_arm(0);
        int64_t failed = keel_buf_text_reserve(h, 1 << 20);
        keel_rt_audit_oom_disarm();
        assert(!failed && keel_buf_byte_len(h) == 2 * sizeof payload);
        keel_buf_free(h);
        assert(keel_rt_audit_live_handles() == handles);
        assert(keel_rt_audit_live_bytes() == bytes);
    }
}

int main(void) {
    discarded_buffers();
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
        if (n > KEEL_STR_INLINE_CAP) assert(keel_str_data(&text) != data);
        assert(keel_buf_byte_len(h) == 0);
        keel_buf_free(h);
        assert(keel_str_len(text) == n);
        assert(memcmp(keel_str_data(&text), bytes, n) == 0);
        assert(keel_rt_audit_live_handles() == before);
    }
    return 0;
}
