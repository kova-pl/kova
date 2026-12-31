#include "kova/runtime/rt_obs_stub.h"
#include <assert.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern bool keel_obs_pred_eval(const keel_obs_pred_insn_t *, uint32_t, const int64_t *);
void keel_trap_with_kind(int kind, const char *msg) {
    fprintf(stderr, "trap %d %s\n", kind, msg);
    abort();
}

static uint64_t ticks = 1;
static uint64_t now(void *unused) {
    (void)unused;
    return __atomic_load_n(&ticks, __ATOMIC_SEQ_CST);
}

static keel_obs_config_t config = {
    .auth = {{1}, {2}}, .worker_count = 256, .ring_capacity = 8,
    .attempts_per_worker = 4, .page_units_per_worker = 16, .probe_units = 4,
    .soft_pressure = 2, .hard_pressure = 4, .max_ttl_ns = 100,
    .budget_window_ns = 1, .cooldown_ns = 10, .probe_window_ns = 2, .clock = now
};
static keel_obs_stub_t *stub;
static const keel_obs_pred_insn_t plan[] = {
    {KEEL_OBS_PRED_LOAD_FIELD,0,0,0,0,0},
    {KEEL_OBS_PRED_RET,0,0,0,0,0}
};

static uint64_t hash(uint64_t h, const void *p, size_t n) {
    const unsigned char *b = p;
    while (n--) h = (h ^ *b++) * UINT64_C(1099511628211);
    return h;
}

static keel_obs_payload_t request(uint32_t key) {
    keel_obs_payload_t p = {0};
    keel_obs_open_v1_t *r = &p.open_v1;
    r->auth = config.auth;
    r->ttl_ns = 10;
    r->site_id = 1;
    r->count = 2;
    memcpy(r->idempotency_key, &key, sizeof(key));
    memcpy(r->plan, plan, sizeof(plan));
    r->cost = (kova_probe_cost_v1_t){
        .magic = KOVA_PROBE_COST_MAGIC, .version = 1, .bytes = 64, .site_id = 1,
        .max_instructions = 2, .max_field_reads = 1, .max_bytes_read = 8,
        .max_call_depth = 1, .max_stack_bytes = 128, .vm_instruction_count = 2,
        .allowed_fields = 3, .sensitive_fields = 4
    };
    return p;
}

static uint32_t install(keel_obs_payload_t *p) {
    uint32_t n = 160+sizeof(plan);
    uint64_t h = hash(UINT64_C(14695981039346656037), config.auth.build_id, 32);
    h = hash(h, &p->open_v1.cost, 56);
    p->open_v1.cost.plan_fingerprint = hash(h, p->open_v1.plan, sizeof(plan));
    return keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, p, &n);
}

static void invalid_plans(void) {
    int64_t fields[3] = {1};
    assert(keel_obs_pred_eval(plan, 2, fields));
    assert(!keel_obs_pred_eval(plan, 33, fields));
    assert(!keel_obs_pred_eval(NULL, 1, fields));
    for (int i = 0; i < 11; ++i) {
        keel_obs_payload_t p = request(1);
        keel_obs_open_v1_t *r = &p.open_v1;
        switch (i) {
            case 0: r->plan[0].dst = 16; break;
            case 1: r->plan[1].src0 = 1; break;
            case 2: r->plan[0].op = KEEL_OBS_PRED_RET; break;
            case 3: r->cost.vm_instruction_count = 3; break;
            case 4: r->cost.max_instructions = 1; break;
            case 5: r->cost.max_bytes_read = 7; break;
            case 6: r->cost.allowed_fields = 7; break;
            case 7: r->cost.function_id = 9; break;
            case 8: r->cost.flags = 1; break;
            case 9: r->plan[0].field_idx = 2; break;
            case 10: r->cost.site_id = 2; break;
        }
        assert(install(&p) == KEEL_OBS_BAD_REQUEST);
    }
    keel_obs_pred_insn_t early[] = {plan[0], plan[1], plan[1]};
    assert(!keel_obs_pred_eval(early, 3, fields));
    for (uint32_t i = 64; i <= 1569; ++i) {
        keel_obs_payload_t p = request(1);
        p.open_v1.plan[0].field_idx = i;
        uint32_t n = i;
        assert(keel_obs_request(stub, KEEL_OBS_OP_OPEN_LEASE, &p, &n) == KEEL_OBS_BAD_REQUEST);
        assert(n == 0);
    }
}

static uint32_t page(uint64_t epoch, uint32_t first, uint64_t cursor, keel_obs_coverage_page_t *out) {
    keel_obs_payload_t p = {0};
    p.coverage = (keel_obs_coverage_req_t){config.auth, first ? KEEL_OBS_PAG3 : KEEL_OBS_COV3,
                                          1, 0, epoch, first, 16, cursor};
    uint32_t len = sizeof(p.coverage);
    uint32_t status = keel_obs_request(stub, KEEL_OBS_OP_OVERVIEW, &p, &len);
    if (len) {
        assert(len == 40+16*32);
        *out = p.coverage_page;
    }
    return status;
}

static void coverage(void) {
    assert(sizeof(keel_obs_payload_t) == 1568);
    keel_obs_payload_t p = request(1);
    assert(install(&p) == KEEL_OBS_OK);
    const uint64_t lease = p.lease.lease_id;
    for (uint32_t id = 0; id < 256; ++id)
        assert(keel_obs_emit_tagged(stub,id,id+1,1) == KEEL_OBS_EMIT_RECORDED);
    assert(keel_obs_emit_tagged(stub,256,1,1) == KEEL_OBS_EMIT_INACTIVE);
    assert(keel_obs_emit_tagged(stub,-1,1,1) == KEEL_OBS_EMIT_INACTIVE);
    keel_obs_coverage_page_t result;
    assert(page(1,0,0,&result) == KEEL_OBS_PARTIAL);
    uint64_t stale = result.next_cursor;
    assert(page(1,16,0,&result) == KEEL_OBS_BAD_REQUEST);
    assert(page(1,32,stale,&result) == KEEL_OBS_EXPIRED);
    uint64_t cursor = 0;
    for (uint32_t first = 0; first < 256; first += 16) {
        if (first == 16) assert(page(2,first,stale,&result) == KEEL_OBS_EXPIRED);
        assert(page(2,first,cursor,&result) == (first == 240 ? KEEL_OBS_OK : KEEL_OBS_PARTIAL));
        assert(result.expected_workers == 256 && result.count == 16 && result.page_generation == 2);
        for (uint32_t j = 0; j < 16; ++j) {
            assert(result.rows[j].worker_id == first+j && result.rows[j].end_seq == 1);
            assert(result.rows[j].lease_generation == lease && result.rows[j].first_seq == 0);
        }
        assert(page(2,first,cursor,&result) == KEEL_OBS_EXPIRED);
        cursor = result.next_cursor;
    }
    assert(!cursor);
    for (uint32_t i = 0; i < 256; ++i) {
        p.poll = (keel_obs_poll_req_t){config.auth,lease,i,1};
        uint32_t n = sizeof(p.poll);
        assert(keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &p, &n) == KEEL_OBS_OK);
        assert(p.page.count == 1 && p.page.records[0].worker_id == i);
        assert(p.page.records[0].fields[0] == i+1 && p.page.records[0].fields[2] == 0);
    }
    for (int i = 0; i < 3; ++i) assert(keel_obs_emit_tagged(stub,0,0,1) == KEEL_OBS_EMIT_FILTERED);
    assert(keel_obs_emit_tagged(stub,0,10,1) == KEEL_OBS_EMIT_THROTTLED);
}

static void half_open_coverage(void) {
    assert(keel_obs_health(stub, config.hard_pressure) == KEEL_OBS_OPEN);
    __atomic_add_fetch(&ticks, config.cooldown_ns, __ATOMIC_SEQ_CST);
    assert(keel_obs_health(stub, 0) == KEEL_OBS_HALF_OPEN);
    keel_obs_payload_t p = request(130);
    assert(install(&p) == KEEL_OBS_OK);
    assert(keel_obs_emit_tagged(stub, 0, 1, 1) == KEEL_OBS_EMIT_RECORDED);
    assert(keel_obs_emit_tagged(stub, 1, 1, 1) == KEEL_OBS_EMIT_INACTIVE);

    uint64_t cursor = 0;
    for (uint32_t first = 0; first < 256; first += 16) {
        keel_obs_coverage_page_t result;
        assert(page(3, first, cursor, &result) == KEEL_OBS_PARTIAL);
        assert(result.partial && result.expected_workers == 256 && result.count == 16);
        for (uint32_t j = 0; j < result.count; ++j) {
            const keel_obs_ring_coverage_t *row = &result.rows[j];
            assert(row->worker_id == first + j && row->lease_generation == p.lease.lease_id);
            assert(row->flags == (first + j == 0 ? KEEL_OBS_COVERAGE_ACTIVE : 0));
            assert(row->end_seq == (first + j == 0 ? 1 : 0));
        }
        cursor = result.next_cursor;
    }
    assert(!cursor);
}

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static int pause_enabled, captured, resume;
static keel_obs_emit_result_t stale_result;

/* The PAL calls this after its fast-path load, before announcing a reader. */
void keel_obs_test_after_capture(void) {
    if (!pause_enabled) return;
    assert(!pthread_mutex_lock(&lock));
    captured = 1;
    assert(!pthread_cond_signal(&changed));
    while (!resume) assert(!pthread_cond_wait(&changed, &lock));
    assert(!pthread_mutex_unlock(&lock));
}

static void *paused_producer(void *tagged) {
    keel_obs_event_rec_t event = {.site_id = 1, .fields = {0, 1, 1}};
    stale_result = tagged ? keel_obs_emit_tagged(stub, 1, 0, 1) : keel_obs_emit(stub, 1, event);
    return NULL;
}

static void replace_same_site(int tagged) {
    stub = keel_obs_init(&config);
    assert(stub);
    keel_obs_payload_t p = request(1);
    assert(install(&p) == KEEL_OBS_OK);
    assert(p.lease.lease_id == 1);
    /* Field 0 rejects the paused event, field 1 accepts it. */
    assert(keel_obs_emit_tagged(stub, 1, 0, 1) == KEEL_OBS_EMIT_FILTERED);

    pthread_t thread;
    captured = resume = 0;
    pause_enabled = 1;
    assert(!pthread_mutex_lock(&lock));
    assert(!pthread_create(&thread, NULL, paused_producer, tagged ? &tagged : NULL));
    while (!captured) assert(!pthread_cond_wait(&changed, &lock));
    __atomic_add_fetch(&ticks, 11, __ATOMIC_SEQ_CST);
    p = request(2);
    p.open_v1.plan[0].field_idx = 1;
    assert(install(&p) == KEEL_OBS_OK);
    const uint64_t lease = p.lease.lease_id;
    assert(lease == 2);
    resume = 1;
    assert(!pthread_cond_signal(&changed));
    assert(!pthread_mutex_unlock(&lock));
    assert(!pthread_join(thread, NULL));
    pause_enabled = 0;

    p.poll = (keel_obs_poll_req_t){config.auth, lease, 1, 1};
    uint32_t n = sizeof(p.poll);
    assert(keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &p, &n) == KEEL_OBS_OK);
    assert(p.page.count == 0 && p.page.dropped == 0);
    assert(stale_result == KEEL_OBS_EMIT_INACTIVE);
    /* A stale evaluation must not spend any of the replacement's attempts. */
    for (uint32_t i = 0; i < config.attempts_per_worker; ++i)
        assert(keel_obs_emit_tagged(stub, 1, 0, 1) == KEEL_OBS_EMIT_RECORDED);
    keel_obs_destroy(stub);
}

static int stop;
static void *producer(void *unused) {
    while (!__atomic_load_n(&stop,__ATOMIC_ACQUIRE)) keel_obs_emit_tagged(stub,1,0,1);
    return unused;
}
static void race(void) {
    pthread_t thread;
    assert(!pthread_create(&thread,NULL,producer,NULL));
    for (unsigned i = 2; i < 130; ++i) {
        __atomic_add_fetch(&ticks,11,__ATOMIC_SEQ_CST);
        uint32_t status;
        keel_obs_payload_t p;
        do {
            p = request(i);
            p.open_v1.plan[0].field_idx = i%2;
            status = install(&p);
        } while (status == KEEL_OBS_UNAVAILABLE);
        assert(status == KEEL_OBS_OK);
        if ((i % 2) == 0) {
            const uint64_t lease = p.lease.lease_id;
            p.poll = (keel_obs_poll_req_t){config.auth, lease, 1, 16};
            uint32_t n = sizeof(p.poll);
            assert(keel_obs_request(stub, KEEL_OBS_OP_POLL_RING, &p, &n) == KEEL_OBS_OK);
            assert(p.page.count == 0 && p.page.dropped == 0);
        }
    }
    __atomic_store_n(&stop,1,__ATOMIC_RELEASE);
    assert(!pthread_join(thread,NULL));
}

int main(void) {
    stub = keel_obs_init(&config);
    assert(stub);
    invalid_plans();
    coverage();
    race();
    half_open_coverage();
    keel_obs_destroy(stub);
    replace_same_site(0);
    replace_same_site(1);
    puts("S6 native OK");
    return 0;
}
