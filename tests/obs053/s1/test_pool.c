#ifdef NDEBUG
#undef NDEBUG
#endif
#include <assert.h>
#include "../../../runtime/native/kova_obs_internal.h"
#ifndef _WIN32
#include <pthread.h>

static void *duplicate(void *unused) {
    (void)unused;
    assert(kova_obs_bind_v3(0, NULL) == KOVA_OBS_DUPLICATE_WRITER);
    kova_obs_emit(2, 0, 0, 0, 0, 0);
    return NULL;
}
#endif

int main(void) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=2,
                                .mapping_budget_bytes=4 * 65536};
    assert(kova_obs_init_v3(&cfg, 11, NULL) == KOVA_OBS_NO_BUDGET);
    cfg.flags = KOVA_OBS_BEST_EFFORT;
    assert(kova_obs_init_v3(&cfg, 11, NULL) == KOVA_OBS_OK);
    assert(obs.depth == 4 && obs.slots == 256 && obs.workers == 1);
    assert(kova_obs_bind_v3(1, NULL) == KOVA_OBS_NO_BUDGET);
    kova_obs_producer_key_t key;
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 1);
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 1);
#ifndef _WIN32
    pthread_t thread;
    assert(!pthread_create(&thread, NULL, duplicate, NULL));
    assert(!pthread_join(thread, NULL));
#endif
    obs_writer_t *w = obs.writers;
    assert((uintptr_t)w % 128 == 0);
    for (unsigned i = 0; i < 250; ++i)
        kova_obs_emit(3, 0, i, 1, i, ~((uint64_t)i));
    obs_segment_t *s = w->segments[w->active];
    assert(s->frame.base.next_seq == 250);
    for (unsigned i = 0; i < 250; ++i)
        assert(s->records[i].arg0 == i && s->records[i].arg1 == ~(uint64_t)i);
    kova_obs_unbind_v3();
    assert(!kova_obs_bind_v3(0, &key) && key.binding_gen == 2);
    kova_obs_unbind_v3();
    kova_obs_ring_shutdown();
}
