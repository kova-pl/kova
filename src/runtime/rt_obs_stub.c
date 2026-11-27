#include "keel/runtime/rt_obs_stub.h"

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "KeelObsWire requires a little-endian target"
#endif

_Static_assert(sizeof(keel_obs_wire_hdr_t) == 32, "wire header layout");
_Static_assert(offsetof(keel_obs_wire_hdr_t, crc32) == 28, "wire CRC offset");
_Static_assert(sizeof(keel_obs_pred_insn_t) == 16, "predicate layout");
_Static_assert(sizeof(keel_obs_event_rec_t) == 64, "event record layout");
_Static_assert(offsetof(keel_obs_entity_snap_t, async_sites) == 52,
               "entity snapshot field offsets");

static uint32_t crc_bytes(uint32_t crc, const unsigned char *bytes, size_t len) {
    for (size_t i = 0; i < len; ++i) {
        crc ^= bytes[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return crc;
}

uint32_t keel_obs_wire_crc32(const keel_obs_wire_hdr_t *header, const void *payload) {
    const uint32_t zero = 0;
    uint32_t crc = crc_bytes(UINT32_MAX, (const unsigned char *)header,
                             offsetof(keel_obs_wire_hdr_t, crc32));
    crc = crc_bytes(crc, (const unsigned char *)&zero, sizeof(zero));
    return ~crc_bytes(crc, payload, header->payload_len);
}

bool keel_obs_pred_verify(const keel_obs_pred_insn_t *plan, uint32_t count,
                          uint64_t allowed_field_mask, uint64_t sensitive_mask) {
    if (!plan || !count || count > KEEL_OBS_PRED_MAX)
        return false;

    const uint64_t readable = allowed_field_mask & ~sensitive_mask;
    unsigned initialized = 0;
    for (uint32_t i = 0; i < count; ++i) {
        const keel_obs_pred_insn_t p = plan[i];
        if ((p.dst | p.src0 | p.src1) >= 16 || p.op > KEEL_OBS_PRED_RET)
            return false;
        if (p.op == KEEL_OBS_PRED_NOP)
            continue;
        if (p.op == KEEL_OBS_PRED_LOAD_FIELD &&
            (p.field_idx >= KEEL_OBS_FIELD_COUNT || !(readable & (UINT64_C(1) << p.field_idx))))
            return false;
        if (p.op >= KEEL_OBS_PRED_EQ && !(initialized & (1u << p.src0)))
            return false;
        if (p.op >= KEEL_OBS_PRED_EQ && p.op <= KEEL_OBS_PRED_BITAND &&
            p.op != KEEL_OBS_PRED_NOT && !(initialized & (1u << p.src1)))
            return false;
        if (p.op == KEEL_OBS_PRED_RET)
            return i + 1 == count;
        initialized |= 1u << p.dst;
    }
    return false;
}

bool keel_obs_pred_eval(const keel_obs_pred_insn_t *plan, uint32_t count,
                        keel_obs_scalars_t scalars) {
    int64_t regs[16] = {0};
    for (uint32_t i = 0; i < count; ++i) {
        const keel_obs_pred_insn_t p = plan[i];
        const int64_t a = regs[p.src0], b = regs[p.src1];
        int64_t value;
        switch (p.op) {
        case KEEL_OBS_PRED_NOP: continue;
        case KEEL_OBS_PRED_LOAD_FIELD: value = scalars.values[p.field_idx]; break;
        case KEEL_OBS_PRED_CONST_I64: value = p.imm; break;
        case KEEL_OBS_PRED_EQ: value = a == b; break;
        case KEEL_OBS_PRED_NE: value = a != b; break;
        case KEEL_OBS_PRED_LT: value = a < b; break;
        case KEEL_OBS_PRED_LE: value = a <= b; break;
        case KEEL_OBS_PRED_GT: value = a > b; break;
        case KEEL_OBS_PRED_GE: value = a >= b; break;
        case KEEL_OBS_PRED_AND: value = a && b; break;
        case KEEL_OBS_PRED_OR: value = a || b; break;
        case KEEL_OBS_PRED_NOT: value = !a; break;
        case KEEL_OBS_PRED_BITAND: value = a & b; break;
        case KEEL_OBS_PRED_RET: return a != 0;
        default: return false;
        }
        regs[p.dst] = value;
    }
    return false;
}
