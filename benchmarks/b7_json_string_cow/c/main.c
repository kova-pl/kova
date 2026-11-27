#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { MAX_TAGS = 4, MAX_ITEMS = 8, MAX_ZONES = 2, VALUES = 1024, STRINGS = 256 };

typedef struct {
    char *sku;
    int64_t qty;
    bool keep;
    char *payload;
    int64_t zones[MAX_ZONES];
    size_t zone_count;
} Item;

typedef struct {
    int64_t id;
    char *status, *currency, *description;
    bool active;
    char *tags[MAX_TAGS];
    Item items[MAX_ITEMS];
    size_t tag_count, item_count;
} Record;

typedef struct {
    char *data;
    size_t len, capacity;
} Buffer;

static uint64_t allocations;

static void require(bool condition, const char *error) {
    if (!condition) {
        fprintf(stderr, "%s\n", error);
        exit(EXIT_FAILURE);
    }
}

static void *allocate(size_t size) {
    void *result = malloc(size);
    require(result != NULL, "out of memory");
    allocations++;
    return result;
}

static char *read_fixture(const char *path) {
    FILE *file = fopen(path, "rb");
    require(file != NULL, "cannot open fixture");
    require(fseek(file, 0, SEEK_END) == 0, "cannot seek fixture");
    long size = ftell(file);
    require(size >= 0 && fseek(file, 0, SEEK_SET) == 0, "cannot size fixture");
    char *data = allocate((size_t)size + 1);
    require(fread(data, 1, (size_t)size, file) == (size_t)size, "short fixture read");
    require(fclose(file) == 0, "cannot close fixture");
    data[size] = 0;
    return data;
}

static void whitespace(const char **p) {
    while (**p == ' ' || **p == '\r' || **p == '\n' || **p == '\t') {
        (*p)++;
    }
}

static bool take(const char **p, char c) {
    whitespace(p);
    if (**p != c) {
        return false;
    }
    (*p)++;
    return true;
}

static void expect(const char **p, char c) {
    require(take(p, c), "unexpected JSON delimiter");
}

static void literal(const char **p, const char *token) {
    whitespace(p);
    size_t len = strlen(token);
    require(strncmp(*p, token, len) == 0, "unexpected JSON token");
    *p += len;
}

static void field(const char **p, const char *key) {
    literal(p, key);
    expect(p, ':');
}

static int64_t integer(const char **p) {
    whitespace(p);
    const char *digits = *p + (**p == '-');
    require(isdigit((unsigned char)*digits), "expected JSON integer");
    require(*digits != '0' || !isdigit((unsigned char)digits[1]), "leading zero");
    char *end;
    errno = 0;
    intmax_t result = strtoimax(*p, &end, 10);
    require(errno == 0 && result >= INT64_MIN && result <= INT64_MAX, "integer overflow");
    *p = end;
    return (int64_t)result;
}

static bool boolean(const char **p) {
    whitespace(p);
    bool result = **p == 't';
    literal(p, result ? "true" : "false");
    return result;
}

static char *string(const char **p) {
    expect(p, '"');
    const char *end = *p;
    while (*end != '"') {
        require((unsigned char)*end >= 32, "unclosed JSON string");
        if (*end++ == '\\') {
            require(*end != 0, "incomplete escape");
            end++;
        }
    }
    char *text = allocate((size_t)(end - *p) + 1);
    char *out = text;
    while (*p != end) {
        char c = *(*p)++;
        if (c == '\\') {
            c = *(*p)++;
            switch (c) {
            case '"': case '\\': case '/': break;
            case 'n': c = '\n'; break;
            case 'r': c = '\r'; break;
            case 't': c = '\t'; break;
            case 'b': c = '\b'; break;
            case 'f': c = '\f'; break;
            default: require(false, "unsupported JSON escape");
            }
        }
        *out++ = c;
    }
    *out = 0;
    (*p)++;
    return text;
}

static Item parse_item(const char **p) {
    Item item = {0};
    expect(p, '{');
    field(p, "\"sku\"");
    item.sku = string(p);
    expect(p, ',');
    field(p, "\"qty\"");
    item.qty = integer(p);
    expect(p, ',');
    field(p, "\"keep\"");
    item.keep = boolean(p);
    expect(p, ',');
    field(p, "\"payload\"");
    item.payload = string(p);
    expect(p, ',');
    field(p, "\"zones\"");
    expect(p, '[');
    if (!take(p, ']')) {
        do {
            require(item.zone_count < MAX_ZONES, "too many zones");
            item.zones[item.zone_count++] = integer(p);
        } while (take(p, ','));
        expect(p, ']');
    }
    expect(p, '}');
    return item;
}

static void parse_record(const char **p, Record *record) {
    expect(p, '{');
    field(p, "\"id\"");
    record->id = integer(p);
    expect(p, ',');
    field(p, "\"status\"");
    record->status = string(p);
    expect(p, ',');
    field(p, "\"currency\"");
    record->currency = string(p);
    expect(p, ',');
    field(p, "\"description\"");
    record->description = string(p);
    expect(p, ',');
    field(p, "\"active\"");
    record->active = boolean(p);
    expect(p, ',');
    field(p, "\"tags\"");
    expect(p, '[');
    record->tag_count = 0;
    if (!take(p, ']')) {
        do {
            require(record->tag_count < MAX_TAGS - 1, "too many tags");
            record->tags[record->tag_count++] = string(p);
        } while (take(p, ','));
        expect(p, ']');
    }
    expect(p, ',');
    field(p, "\"items\"");
    expect(p, '[');
    record->item_count = 0;
    if (!take(p, ']')) {
        do {
            require(record->item_count < MAX_ITEMS - 1, "too many items");
            record->items[record->item_count++] = parse_item(p);
        } while (take(p, ','));
        expect(p, ']');
    }
    expect(p, '}');
}

static char *append_suffix(char *text, const char *suffix) {
    size_t size = strlen(text), tail_size = strlen(suffix) + 1;
    char *result = allocate(size + tail_size);
    memcpy(result, text, size);
    memcpy(result + size, suffix, tail_size);
    free(text);
    return result;
}

static int64_t transform(Record *r) {
    bool processed = strcmp(r->status, "new") == 0 && r->active;
    free(r->status);
    r->status = processed ? "processed" : "queued";
    r->description = append_suffix(r->description, " | validated");
    r->active = !r->active;
    r->tags[r->tag_count++] = "audited";

    int64_t sum = r->id;
    size_t kept = 0;
    for (size_t i = 0; i < r->item_count; i++) {
        Item item = r->items[i];
        if (item.keep) {
            item.qty += r->id % 7;
            item.payload = append_suffix(item.payload, " | checked");
            sum += item.qty;
            for (size_t z = 0; z < item.zone_count; z++) {
                sum += item.zones[z];
            }
            r->items[kept++] = item;
        } else {
            free(item.sku);
            free(item.payload);
        }
    }
    r->items[kept++] = (Item){.sku = "audit", .qty = 1, .keep = true, .payload = r->description};
    r->item_count = kept;
    return sum + 1;
}

static void destroy_transformed(const Record *r) {
    free(r->currency);
    free(r->description);
    // The appended tag and SKU are literals. The audit payload aliases description.
    for (size_t i = 0; i + 1 < r->tag_count; i++) {
        free(r->tags[i]);
    }
    for (size_t i = 0; i + 1 < r->item_count; i++) {
        free(r->items[i].sku);
        free(r->items[i].payload);
    }
}

static void write_bytes(Buffer *b, const char *data, size_t size) {
    if (b->len + size > b->capacity) {
        size_t capacity = b->capacity ? b->capacity * 2 : 512;
        if (capacity < b->len + size) {
            capacity = b->len + size;
        }
        char *new_data = realloc(b->data, capacity);
        require(new_data != NULL, "out of memory");
        allocations++;
        b->data = new_data;
        b->capacity = capacity;
    }
    memcpy(b->data + b->len, data, size);
    b->len += size;
}

static void write_text(Buffer *b, const char *s) {
    write_bytes(b, s, strlen(s));
}

static void write_string(Buffer *b, const char *s) {
    write_text(b, "\"");
    for (; *s; s++) {
        switch (*s) {
        case '"': write_text(b, "\\\""); break;
        case '\\': write_text(b, "\\\\"); break;
        case '\n': write_text(b, "\\n"); break;
        case '\r': write_text(b, "\\r"); break;
        case '\t': write_text(b, "\\t"); break;
        case '\b': write_text(b, "\\b"); break;
        case '\f': write_text(b, "\\f"); break;
        default: write_bytes(b, s, 1); break;
        }
    }
    write_text(b, "\"");
}

static void write_i64(Buffer *b, int64_t n) {
    char text[32];
    int len = snprintf(text, sizeof(text), "%" PRId64, n);
    write_bytes(b, text, (size_t)len);
}

static void serialize(Buffer *b, const Record *r) {
    write_text(b, "{\"id\":");
    write_i64(b, r->id);
    write_text(b, ",\"status\":");
    write_string(b, r->status);
    write_text(b, ",\"currency\":");
    write_string(b, r->currency);
    write_text(b, ",\"description\":");
    write_string(b, r->description);
    write_text(b, r->active ? ",\"active\":true,\"tags\":[" : ",\"active\":false,\"tags\":[");
    for (size_t i = 0; i < r->tag_count; i++) {
        if (i) write_text(b, ",");
        write_string(b, r->tags[i]);
    }
    write_text(b, "],\"items\":[");
    for (size_t i = 0; i < r->item_count; i++) {
        const Item *item = &r->items[i];
        if (i) write_text(b, ",");
        write_text(b, "{\"sku\":");
        write_string(b, item->sku);
        write_text(b, ",\"qty\":");
        write_i64(b, item->qty);
        write_text(b, item->keep ? ",\"keep\":true,\"payload\":" : ",\"keep\":false,\"payload\":");
        write_string(b, item->payload);
        write_text(b, ",\"zones\":[");
        for (size_t z = 0; z < item->zone_count; z++) {
            if (z) write_text(b, ",");
            write_i64(b, item->zones[z]);
        }
        write_text(b, "]}");
    }
    write_text(b, "]}\n");
}

static uint64_t now_ns(void) {
    struct timespec time;
    require(clock_gettime(CLOCK_MONOTONIC, &time) == 0, "clock_gettime failed");
    return (uint64_t)time.tv_sec * 1000000000 + (uint64_t)time.tv_nsec;
}

static void json_work(const char *path, int64_t count) {
    uint64_t start = now_ns();
    char *fixture = read_fixture(path);
    const char *cursor = fixture;
    uint64_t hash = UINT64_C(14695981039346656037);
    int64_t sum = 0;
    for (int64_t i = 0; i < count; i++) {
        Record record;
        parse_record(&cursor, &record);
        sum += transform(&record);
        Buffer output = {0};
        serialize(&output, &record);
        for (size_t j = 0; j < output.len; j++) {
            hash = (hash ^ (unsigned char)output.data[j]) * UINT64_C(1099511628211);
        }
        free(output.data);
        destroy_transformed(&record);
    }
    whitespace(&cursor);
    require(!*cursor, "wrong fixture record count");
    free(fixture);
    printf("json %" PRIu64 " %" PRId64 " %" PRIu64 " %" PRIu64 "\n",
           hash, sum, now_ns() - start, allocations);
}

typedef struct {
    char text[96];
    size_t size;
} Payload;

static int64_t sample(const int64_t *values, const Payload *payload, size_t index) {
    const Payload *s = &payload[index % STRINGS];
    return values[index] + (int64_t)s->size + s->text[s->size - 1];
}

static int64_t *copy_values(const int64_t *values) {
    size_t size = VALUES * sizeof(*values);
    int64_t *snapshot = allocate(size);
    memcpy(snapshot, values, size);
    return snapshot;
}

static int64_t fork_write(const int64_t *values, const Payload *payload, size_t index, int64_t delta) {
    int64_t *snapshot = copy_values(values);
    snapshot[index] += delta;
    // Make the full snapshot observable to the compiler.
    __asm__ volatile("" : : "r"(snapshot) : "memory");
    int64_t result = sample(snapshot, payload, index) + snapshot[(index + 1) % VALUES];
    free(snapshot);
    return result;
}

static void validate_fork_snapshot(const int64_t *values) {
    size_t size = VALUES * sizeof(*values);
    int64_t *expected = malloc(size);
    require(expected != NULL, "out of memory");
    memcpy(expected, values, size);
    int64_t *snapshot = copy_values(values);
    const size_t changed = 17;
    const int64_t delta = 7;
    snapshot[changed] += delta;
    __asm__ volatile("" : : "r"(snapshot) : "memory");
    for (size_t i = 0; i < VALUES; i++) {
        int64_t want = expected[i] + (i == changed ? delta : 0);
        require(snapshot[i] == want, "fork snapshot did not copy every element");
    }
    for (size_t i = 0; i < VALUES; i++) {
        require(values[i] == expected[i], "fork changed the original");
    }
    free(snapshot);
    free(expected);
}

static void cow_work(const char *phase, int64_t count) {
    bool unique = strcmp(phase, "unique_inplace") == 0;
    bool shared = strcmp(phase, "shared_read") == 0;
    require(unique || shared || strcmp(phase, "fork_write") == 0, "unknown phase");
    int64_t values[VALUES];
    Payload payload[STRINGS];
    for (size_t i = 0; i < VALUES; i++) {
        values[i] = (int64_t)(3 * i + 1);
    }
    for (size_t i = 0; i < STRINGS; i++) {
        const char *suffix = i % 2 ? "-retained warehouse payload for inventory reconciliation and carrier handoff" : "";
        int size = snprintf(payload[i].text, sizeof(payload[i].text), "slot-%zu%s", i, suffix);
        require(size > 0 && (size_t)size < sizeof(payload[i].text), "payload too long");
        payload[i].size = (size_t)size;
    }
    if (!unique && !shared) {
        validate_fork_snapshot(values);
    }
    allocations = 0;

    int64_t sum = 0;
    uint64_t start = now_ns();
    for (int64_t i = 0; i < count; i++) {
        size_t index = (size_t)(i * 17 + 5) % VALUES;
        int64_t delta = i % 13 + 1;
        if (unique) {
            values[index] += delta;
            sum += sample(values, payload, index);
        } else if (shared) {
            for (size_t consumer = 0; consumer < 4; consumer++) {
                sum += sample(values, payload, (index + consumer * 257) % VALUES);
            }
        } else {
            int64_t original = values[index];
            sum += fork_write(values, payload, index, delta) + values[index];
            require(values[index] == original, "fork changed the original");
        }
    }
    printf("%s %" PRId64 " %" PRIu64 " %" PRIu64 "\n", phase, sum, now_ns() - start, allocations);
}

int main(int argc, char **argv) {
    require(argc >= 3, "expected phase and count");
    char *end;
    errno = 0;
    intmax_t count = strtoimax(argv[2], &end, 10);
    require(errno == 0 && *end == 0 && count > 0 && count <= 1000000, "invalid count");
    if (strcmp(argv[1], "json") == 0) {
        require(argc == 4, "expected JSON fixture path");
        json_work(argv[3], (int64_t)count);
    } else {
        cow_work(argv[1], (int64_t)count);
    }
    return 0;
}
