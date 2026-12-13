#include "keel/runtime/rt_types.h"
#include "keel/runtime/rt_collections.h"
#include <assert.h>
#include <string.h>

int main(void) {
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
    int64_t h = keel_buf_text_reserve(0, 1);
    keel_buf_push_span(h, payload, sizeof payload);
    keel_str_t text = *(keel_str_t*)(uintptr_t)keel_buf_take_text_value(h);
    keel_buf_free(h);
    assert(keel_str_len(text) == sizeof payload);
    assert(!memcmp(keel_str_data(&text), payload, sizeof payload));
    return 0;
}
