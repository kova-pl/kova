#ifndef KEEL_OBS_LOG_EXPORT_H
#define KEEL_OBS_LOG_EXPORT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum { KEEL_LOG_EXPORT_CAPACITY = 128 };

typedef struct {
    uint32_t site_id;
    uint32_t severity;
    uint64_t span_id;
    uint64_t log_seq;
    uint64_t trace_id_hi;
    uint64_t trace_id_lo;
    uint64_t mono_ns;
    uint64_t task_id_gen;
    uint64_t reserved0;
} keel_obs_log_anchor_t;

typedef struct {
    uint32_t len;
    uint32_t truncated;
    uint8_t bytes[128];
} keel_obs_log_text_t;

typedef struct {
    uint32_t key_id;
    uint32_t kind;
    int64_t number;
    keel_obs_log_text_t key;
    keel_obs_log_text_t text;
} keel_obs_log_field_t;

typedef struct {
    keel_obs_log_anchor_t anchor;
    uint32_t field_count;
    uint32_t reserved;
    keel_obs_log_text_t message;
    keel_obs_log_field_t fields[8];
} keel_obs_log_record_t;

_Static_assert(sizeof(keel_obs_log_anchor_t) == 64, "scalar log anchor ABI");
_Static_assert(offsetof(keel_obs_log_record_t, fields) == 208, "log record field offset");
_Static_assert(sizeof(keel_obs_log_record_t) == 2512, "bounded log record ABI");

typedef struct {
    keel_obs_log_anchor_t anchor;
    uint64_t depth;
} keel_obs_log_submit_t;

_Static_assert(sizeof(keel_obs_log_submit_t) == 72, "log submission ABI");

keel_obs_log_submit_t keel_obs_log_submit(keel_obs_log_record_t record, uint32_t limit);
keel_obs_log_submit_t keel_obs_log_submit_report(keel_obs_log_record_t record, uint32_t limit,
                                                 const uint8_t *payload, uint64_t payload_len);
keel_obs_log_record_t keel_obs_log_poll(void);
uint64_t keel_obs_log_report_len(void);
uint8_t keel_obs_log_report_byte(uint64_t index);
void keel_obs_log_set_manual_polling(bool manual);
uint64_t keel_obs_log_dropped(void);

#if defined(__linux__)
void keel_obs_flight_log_anchor(const keel_obs_log_anchor_t* anchor);
#endif
#endif
