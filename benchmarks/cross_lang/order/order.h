#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    int id, qty, unit;
    char *sku;
    size_t sku_len;
} Order;

static int decimal(const char *s, size_t len) {
    if (s[0] == '0') return -1;
    int n = 0;
    for (size_t i = 0; i < len; ++i) {
        if (s[i] < '0' || s[i] > '9') return -1;
        n = n * 10 + s[i] - '0';
    }
    return n;
}

static bool parse_order(const char *s, Order *o) {
    const size_t n = strlen(s);
    if (n < 49 || n > 300 || memcmp(s, "{\"id\":", 6) || memcmp(s+12, ",\"sku\":\"", 8) ||
        memcmp(s+n-24, "\",\"qty\":", 8) || memcmp(s+n-14, ",\"unit\":", 8) || s[n-1] != '}')
        return false;
    const int id = decimal(s+6, 6), qty = decimal(s+n-16, 2), unit = decimal(s+n-6, 5);
    const size_t sku_len = n - 44;
    const char *sku = s + 20;
    if (id < 0 || qty < 0 || unit < 0 || memcmp(sku, "sku-", 4)) return false;
    for (size_t i = 4; i < sku_len; ++i) {
        const char c = sku[i];
        if (!(('a' <= c && c <= 'z') || ('0' <= c && c <= '9') || c == '-')) return false;
    }
    *o = (Order){id, qty, unit, strndup(sku, sku_len), sku_len};
    if (!o->sku) abort();
    return true;
}

static char *format_order(Order order) {
    const size_t capacity = 40 + order.sku_len;
    char *out = malloc(capacity);
    if (!out || snprintf(out, capacity, "{\"id\":%d,\"sku\":\"%s\",\"total\":%d}",
                         order.id, order.sku, order.qty * order.unit) >= (int)capacity) abort();
    return out;
}

static inline void order_fixture(char *dst, size_t cap, int id, const char *sku, int qty, int unit) {
    if (snprintf(dst, cap, "{\"id\":%d,\"sku\":\"%s\",\"qty\":%d,\"unit\":%d}", id, sku, qty, unit)
        >= (int)cap) abort();
}
