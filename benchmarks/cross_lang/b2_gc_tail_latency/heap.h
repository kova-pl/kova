#include "../order/order.h"
#include <inttypes.h>
#include <time.h>

typedef struct Node {
    struct Node *next;
    uint64_t id, payload[126];
} Node;

static int run_heap(void) {
    _Static_assert(sizeof(Node) == 1024, "unexpected node layout");
    Node *head = NULL;
    uint64_t payload[126];
    for (size_t i = 0; i < 126; ++i) payload[i] = i + 1;
    for (size_t id = 0; id < 262144; ++id) {
        Node *node = malloc(sizeof(*node));
        if (!node) abort();
        node->next = head;
        node->id = id;
        memcpy(node->payload, payload, sizeof(payload));
        head = node;
    }
    char sku[257] = "sku-";
    for (size_t i = 0; i < 21; ++i) memcpy(sku + 4 + i*12, "abcdefghijkl", 12);
    char fixtures[32][301];
    for (int i = 0; i < 32; ++i)
        order_fixture(fixtures[i], sizeof(fixtures[i]), 100000+i, sku, 10+i%9, 10000+i);
    uint64_t *latencies = calloc(50000, sizeof(*latencies));
    if (!latencies) abort();
    uint64_t checksum = 0;
    const uint64_t start = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    for (size_t request = 0; request < 50000; ++request) {
        const uint64_t before = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        uint64_t request_checksum = 0;
        for (size_t line = 0; line < 32; ++line) {
            Order order;
            if (!parse_order(fixtures[(request+line)%32], &order)) abort();
            char *body = format_order(order);
            uint32_t hash = 0;
            for (const unsigned char *p = (unsigned char *)body; *p; ++p) hash = hash*31 + *p;
            request_checksum += hash;
            free(body);
            free(order.sku);
        }
        latencies[request] = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - before;
        checksum += request_checksum;
    }
    const uint64_t elapsed = clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - start;
    uint64_t graph_checksum = 0;
    size_t count = 0;
    while (head) {
        Node *node = head;
        graph_checksum += node->id + node->payload[node->id%126];
        ++count;
        head = node->next;
        free(node);
    }
    if (count != 262144) abort();
    printf("heap %" PRIu64 " %" PRIu64 " %" PRIu64 " -1\n", elapsed, graph_checksum, checksum);
    for (size_t i = 0; i < 50000; ++i) printf("%" PRIu64 "\n", latencies[i]);
    free(latencies);
    return 0;
}
