#ifdef NDEBUG
#undef NDEBUG
#endif
#include "../../../runtime/native/kova_obs_internal.h"
#include <assert.h>
#include <stdio.h>
#ifndef _WIN32
#include <pthread.h>
static atomic_bool stalled, release;
static void *stall(void *unused) {
    (void)unused;
    assert(!kova_obs_bind_v3(1, NULL));
    atomic_store(&stalled, true);
    while (!atomic_load(&release)) obs_sleep();
    kova_obs_unbind_v3();
    return NULL;
}
#endif
static atomic_bool blocked, resume;
static void wait_flush(void) {
    atomic_store(&blocked, true);
    while (!atomic_load(&resume)) obs_sleep();
}
int main(void) {
    kova_obs_config_v3_t cfg = {.abi_size=sizeof(cfg), .expected_producers=2};
    assert(!kova_obs_init_v3(&cfg, 21, NULL));
    assert(!kova_obs_bind_v3(0, NULL));
#ifndef _WIN32
    pthread_t thread;
    assert(!pthread_create(&thread,NULL,stall,NULL));
    while (!atomic_load(&stalled)) obs_sleep();
#endif
    ctrl.before_flush = wait_flush;
    kova_obs_emit(3,0,0,0,42,123);
    uint64_t start = kova_obs_mono_ns();
    kova_exec_request(kova_exec_current_flags(), KOVA_EXEC_OBS_FLUSH | KOVA_EXEC_CANCEL);
    kova_exec_safepoint_poll();
    assert(kova_exec_take(kova_exec_current_flags()) == KOVA_EXEC_CANCEL);
    while (!atomic_load(&blocked)) {
        assert(kova_obs_mono_ns() - start < 1000000000);
        obs_sleep();
    }
    assert(kova_obs_mono_ns() - start >= 10000000);
    assert(kova_obs_request_capture(0, 0, NULL) == KOVA_OBS_BUSY);
    for (uint32_t i = 0; i < 20000; ++i) kova_obs_emit(3,0,0,0,i,1);
    assert(atomic_load(&obs.writers->published) == 20001);
    kova_obs_crash_publish(4, UINT64_MAX);
    assert(!kova_obs_crash_flush_best_effort(start + 2000000000));
    assert(ctrl.fatal.sequence == 20001 && ctrl.fatal.task == UINT64_MAX);
    atomic_store(&resume, true);
    kova_obs_capture_result_t result;
    assert(kova_obs_wait_persisted(atomic_load(&ctrl.request), start+2000000000, &result) == KOVA_OBS_PARTIAL);
    assert(result.expected == 2 && result.participating == 1 && result.retained == 1);
    kova_obs_record_t rec;
    kova_obs_decoded_snapshot_t out = {.slots=&rec,.capacity=1};
    assert(kova_obs_ring_decode_file(obs.path, &out) && rec.arg0 == 42);
    FILE *f = fopen(obs.path,"r+b");
    uint64_t corrupt = UINT64_MAX;
    assert(f && !fseek(f,64+24,SEEK_SET) && fwrite(&corrupt,8,1,f)==1 && !fclose(f));
    assert(!kova_obs_ring_decode_file(obs.path,&out));
#ifndef _WIN32
    atomic_store(&release,true);
    assert(!pthread_join(thread,NULL));
#endif
    kova_obs_ring_test_reset();
}
