#include "keel/runtime/rt_view_sandbox.h"

enum {
    key_id_offset = 5,
    signature_offset = key_id_offset + KEEL_VPKG_KEY_ID_SIZE,
    lengths_offset = signature_offset + KEEL_ED25519_SIGNATURE_SIZE,
};
_Static_assert(KEEL_VPKG_HEADER_SIZE == lengths_offset + 8, "KVPK v1 header layout");

static uint32_t read_le32(const uint8_t bytes[4]) {
    return (uint32_t)bytes[0] | ((uint32_t)bytes[1] << 8) |
           ((uint32_t)bytes[2] << 16) | ((uint32_t)bytes[3] << 24);
}

static bool key_id_equal(const uint8_t* a, const uint8_t* b) {
    for (size_t i = 0; i < KEEL_VPKG_KEY_ID_SIZE; ++i) {
        if (a[i] != b[i]) return false;
    }
    return true;
}

static bool valid_utf8(const uint8_t* text, size_t len) {
    size_t i = 0;
    while (i < len) {
        uint8_t lead = text[i++];
        if (lead < 0x80) continue;
        if (lead < 0xc2 || lead > 0xf4) return false;

        size_t extra = 1;
        if (lead >= 0xf0) extra = 3;
        else if (lead >= 0xe0) extra = 2;
        if (extra > len - i) return false;

        /* Exclude overlong encodings, surrogates and values above U+10FFFF. */
        uint8_t second = text[i];
        if ((lead == 0xe0 && second < 0xa0) || (lead == 0xed && second > 0x9f) ||
            (lead == 0xf0 && second < 0x90) || (lead == 0xf4 && second > 0x8f)) return false;
        for (size_t j = 0; j < extra; ++j) {
            if ((text[i++] & 0xc0u) != 0x80u) return false;
        }
    }
    return true;
}

KeelViewPackageStatus keel_kviewpkg_verify(const uint8_t* pkg_bytes, size_t pkg_len,
                                          const KeelViewTrustedRoot* trusted_root_pubkeys,
                                          size_t root_count, KeelViewPackage* out_view) {
    if (out_view == NULL) return KEEL_VPKG_ERR_FORMAT;
    out_view->manifest = NULL;
    out_view->manifest_len = 0;
    out_view->payload = NULL;
    out_view->payload_len = 0;

    if (pkg_bytes == NULL || pkg_len < KEEL_VPKG_HEADER_SIZE ||
        pkg_bytes[0] != 'K' || pkg_bytes[1] != 'V' || pkg_bytes[2] != 'P' ||
        pkg_bytes[3] != 'K' || pkg_bytes[4] != KEEL_VPKG_VERSION) return KEEL_VPKG_ERR_FORMAT;

    uint32_t payload_len = read_le32(pkg_bytes + lengths_offset);
    uint32_t manifest_len = read_le32(pkg_bytes + lengths_offset + 4);
    size_t body_len = pkg_len - KEEL_VPKG_HEADER_SIZE;
    if (manifest_len > body_len || payload_len != body_len - manifest_len)
        return KEEL_VPKG_ERR_FORMAT;

    const KeelViewTrustedRoot* root = NULL;
    if (trusted_root_pubkeys == NULL) return KEEL_VPKG_ERR_UNTRUSTED_KEY;
    for (size_t i = 0; i < root_count; ++i) {
        if (key_id_equal(pkg_bytes + key_id_offset, trusted_root_pubkeys[i].key_id)) {
            if (root != NULL) return KEEL_VPKG_ERR_UNTRUSTED_KEY;
            root = &trusted_root_pubkeys[i];
        }
    }
    if (root == NULL) return KEEL_VPKG_ERR_UNTRUSTED_KEY;
    if (!keel_ed25519_verify_parts(pkg_bytes + signature_offset, root->public_key,
                                   pkg_bytes, signature_offset,
                                   pkg_bytes + lengths_offset, pkg_len - lengths_offset))
        return KEEL_VPKG_ERR_BAD_SIG;

    const uint8_t* manifest = pkg_bytes + KEEL_VPKG_HEADER_SIZE;
    if (!valid_utf8(manifest, manifest_len)) return KEEL_VPKG_ERR_FORMAT;
    out_view->manifest = manifest;
    out_view->manifest_len = manifest_len;
    out_view->payload = manifest + manifest_len;
    out_view->payload_len = payload_len;
    return KEEL_VPKG_OK;
}

void keel_view_budget_init(KeelViewBudget* budget,
                           const char* const* allowed_egress_hosts, size_t host_count) {
    budget->max_view_nodes = KEEL_VIEW_DEFAULT_MAX_NODES;
    budget->live_view_nodes = 0;
    budget->max_view_depth = KEEL_VIEW_DEFAULT_MAX_DEPTH;
    budget->current_depth = 0;
    budget->max_event_steps = KEEL_VIEW_DEFAULT_MAX_EVENT_STEPS;
    budget->event_steps_used = 0;
    budget->allowed_egress_hosts = allowed_egress_hosts;
    budget->allowed_egress_host_count = host_count;
}

void keel_view_budget_begin_event(KeelViewBudget* budget) {
    budget->event_steps_used = 0;
}

KeelViewBudgetStatus keel_view_budget_alloc_node(KeelViewBudget* budget) {
    if (budget == NULL || budget->live_view_nodes >= budget->max_view_nodes)
        return KEEL_VBUDGET_NODE_LIMIT;
    ++budget->live_view_nodes;
    return KEEL_VBUDGET_OK;
}

KeelViewBudgetStatus keel_view_budget_free_node(KeelViewBudget* budget) {
    if (budget == NULL || budget->live_view_nodes == 0) return KEEL_VBUDGET_NODE_LIMIT;
    --budget->live_view_nodes;
    return KEEL_VBUDGET_OK;
}

KeelViewBudgetStatus keel_view_budget_enter_depth(KeelViewBudget* budget) {
    if (budget == NULL || budget->current_depth >= budget->max_view_depth)
        return KEEL_VBUDGET_DEPTH_LIMIT;
    ++budget->current_depth;
    return KEEL_VBUDGET_OK;
}

KeelViewBudgetStatus keel_view_budget_leave_depth(KeelViewBudget* budget) {
    if (budget == NULL || budget->current_depth == 0) return KEEL_VBUDGET_DEPTH_LIMIT;
    --budget->current_depth;
    return KEEL_VBUDGET_OK;
}

KeelViewBudgetStatus keel_view_budget_charge_steps(KeelViewBudget* budget, uint64_t steps) {
    if (budget == NULL || budget->event_steps_used > budget->max_event_steps ||
        steps > budget->max_event_steps - budget->event_steps_used) return KEEL_VBUDGET_STEP_LIMIT;
    budget->event_steps_used += (uint32_t)steps;
    return KEEL_VBUDGET_OK;
}

static unsigned char ascii_lower(unsigned char c) {
    return c >= 'A' && c <= 'Z' ? (unsigned char)(c + ('a' - 'A')) : c;
}

static bool ascii_digit(unsigned char c) {
    return c >= '0' && c <= '9';
}

static bool ascii_hex(unsigned char c) {
    c = ascii_lower(c);
    return ascii_digit(c) || (c >= 'a' && c <= 'f');
}

static bool ascii_prefix(const char* text, const char* prefix) {
    for (; *prefix != '\0'; ++prefix, ++text) {
        if (ascii_lower((unsigned char)*text) != (unsigned char)*prefix) return false;
    }
    return true;
}

static bool matches_host(const char* host, size_t len, const char* pattern) {
    for (size_t i = 0; i < len; ++i) {
        if (pattern[i] == '\0' ||
            ascii_lower((unsigned char)host[i]) != ascii_lower((unsigned char)pattern[i]))
            return false;
    }
    return pattern[len] == '\0';
}

static bool valid_ipv4(const char* start, const char* end) {
    for (size_t part = 0; part < 4; ++part) {
        const char* first = start;
        unsigned value = 0;
        while (start != end && ascii_digit((unsigned char)*start)) {
            value = value * 10 + (unsigned)(*start++ - '0');
            if (value > 255 || (start - first > 1 && *first == '0')) return false;
        }
        if (start == first) return false;
        if (part == 3) return start == end;
        if (start == end || *start++ != '.') return false;
    }
    return false;
}

static bool valid_ipv6(const char* start, const char* end) {
    size_t groups = 0;
    bool compressed = false;
    if (start == end) return false;
    if (*start == ':') {
        ++start;
        if (start == end || *start++ != ':') return false;
        compressed = true;
    }
    while (start != end) {
        const char* group = start;
        while (start != end && ascii_hex((unsigned char)*start)) ++start;
        if (start == group) return false;
        if (start != end && *start == '.') {
            if (!valid_ipv4(group, end)) return false;
            groups += 2;
            break;
        }
        if (start - group > 4 || ++groups > 8) return false;
        if (start == end) break;
        if (*start++ != ':' || start == end) return false;
        if (*start == ':') {
            if (compressed) return false;
            compressed = true;
            ++start;
        }
    }
    return compressed ? groups < 8 : groups == 8;
}

static bool numeric_label(const char* start, const char* end) {
    /* Browser URL parsers may interpret numeric hosts as IPv4. Require
     * canonical dotted decimal for DNS-looking hosts with numeric endings. */
    bool hex = end - start >= 2 && start[0] == '0' && ascii_lower((unsigned char)start[1]) == 'x';
    if (hex) start += 2;
    while (start != end) {
        unsigned char c = (unsigned char)*start++;
        if (!(hex ? ascii_hex(c) : ascii_digit(c))) return false;
    }
    return true;
}

static bool valid_dns_or_ipv4(const char* start, const char* end, bool* dns) {
    if (end == start || end - start > 253) return false;
    const char* label = start;
    for (const char* p = start; p != end; ++p) {
        unsigned char c = ascii_lower((unsigned char)*p);
        if (c == '.') {
            if (p == label || p[-1] == '-') return false;
            label = p + 1;
        } else {
            if (p - label >= 63) return false;
            if (c == '-' && p != label) continue;
            if (!ascii_digit(c) && (c < 'a' || c > 'z')) return false;
        }
    }
    if (end == label || end[-1] == '-') return false;
    *dns = !numeric_label(label, end);
    return *dns || valid_ipv4(start, end);
}

static bool valid_port(const char* start, const char* end) {
    if (start == end || end - start > 5) return false;
    unsigned port = 0;
    for (const char* p = start; p != end; ++p) {
        if (!ascii_digit((unsigned char)*p)) return false;
        port = port * 10 + (unsigned)(*p - '0');
        if (port > 65535) return false;
    }
    return true;
}

KeelViewBudgetStatus keel_view_sandbox_check_egress(const KeelViewBudget* budget,
                                                    const char* url) {
    if (budget == NULL || budget->allowed_egress_hosts == NULL || url == NULL)
        return KEEL_VBUDGET_EGRESS_DENIED;
    const char* host;
    if (ascii_prefix(url, "https://")) host = url + 8;
    else if (ascii_prefix(url, "http://")) host = url + 7;
    else return KEEL_VBUDGET_EGRESS_DENIED;

    /* At most 253 host bytes plus a colon and a five-digit port. */
    const char* authority_end = host;
    while (*authority_end != '\0' && *authority_end != '/' &&
           *authority_end != '?' && *authority_end != '#') {
        if (authority_end - host == 259) return KEEL_VBUDGET_EGRESS_DENIED;
        ++authority_end;
    }
    if (authority_end == host) return KEEL_VBUDGET_EGRESS_DENIED;

    const char* host_end = host;
    bool dns = false;
    if (*host == '[') {
        while (host_end != authority_end && *host_end != ']') ++host_end;
        if (host_end == authority_end || !valid_ipv6(host + 1, host_end))
            return KEEL_VBUDGET_EGRESS_DENIED;
        ++host_end;
    } else {
        while (host_end != authority_end && *host_end != ':') ++host_end;
        if (!valid_dns_or_ipv4(host, host_end, &dns)) return KEEL_VBUDGET_EGRESS_DENIED;
    }
    if (host_end != authority_end &&
        (*host_end != ':' || !valid_port(host_end + 1, authority_end)))
        return KEEL_VBUDGET_EGRESS_DENIED;

    /* Reject characters HTTP clients may strip or treat as delimiters. */
    for (const char* p = authority_end; *p != '\0'; ++p) {
        unsigned char c = (unsigned char)*p;
        if (c <= ' ' || c == 0x7f || c == '\\') return KEEL_VBUDGET_EGRESS_DENIED;
    }

    for (size_t i = 0; i < budget->allowed_egress_host_count; ++i) {
        const char* pattern = budget->allowed_egress_hosts[i];
        if (pattern == NULL) continue;
        if (dns && pattern[0] == '*' && pattern[1] == '.') {
            for (const char* dot = host; dot != host_end; ++dot) {
                if (*dot == '.' && matches_host(dot + 1, (size_t)(host_end - dot - 1), pattern + 2))
                    return KEEL_VBUDGET_OK;
            }
        } else if (matches_host(host, (size_t)(host_end - host), pattern)) {
            return KEEL_VBUDGET_OK;
        }
    }
    return KEEL_VBUDGET_EGRESS_DENIED;
}
