#include "kova_obs_internal.h"
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
typedef HANDLE thread_t;
#define THREAD(name) static DWORD WINAPI name(void *arg)
static bool start_thread(thread_t *t, LPTHREAD_START_ROUTINE fn) {
    return (*t = CreateThread(NULL, 0, fn, NULL, 0, NULL)) != NULL;
}
static void join_thread(thread_t t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); }
#else
#include <pthread.h>
typedef pthread_t thread_t;
#define THREAD(name) static void *name(void *arg)
static bool start_thread(thread_t *t, void *(*fn)(void *)) {
    return pthread_create(t, NULL, fn, NULL) == 0;
}
static void join_thread(thread_t t) { pthread_join(t, NULL); }
#endif

obs_control_t ctrl;
static thread_t collector;
static _Atomic uint64_t next_capture;

static bool pin(kova_obs_reader_t *r) {
    for (unsigned retry = 0; retry < 3; ++retry) {
        uint64_t e = atomic_load(&ctrl.epoch);
        atomic_store(&r->announced, e);
        r->dir = atomic_load(&ctrl.directory);
        if (atomic_load(&ctrl.epoch) == e) return true;
        atomic_store(&r->announced, 0);
    }
    return false;
}

int kova_obs_reader_acquire(kova_obs_reader_t **out) {
    if (!out || !obs_enter()) return KOVA_OBS_CLOSED;
    *out = NULL;
    for (uint32_t i = 0; i < obs.readers; ++i) {
        kova_obs_reader_t *r = ctrl.readers + i;
        bool unused = false;
        if (!atomic_compare_exchange_strong(&r->used, &unused, true)) continue;
        if (pin(r)) {
            *out = r;
            return KOVA_OBS_OK;
        }
        atomic_store(&r->used, false);
        break;
    }
    obs_leave();
    return KOVA_OBS_BUSY;
}

void kova_obs_reader_release(kova_obs_reader_t *r) {
    if (!r) return;
    atomic_store(&r->announced, 0);
    atomic_store(&r->used, false);
    obs_leave();
}

size_t kova_obs_reader_count(const kova_obs_reader_t *r) { return r->dir->count; }

const kova_obs_header_v3_t *kova_obs_reader_frame(const kova_obs_reader_t *r, size_t i) {
    return i < r->dir->count ? &r->dir->items[i]->frame : NULL;
}

static uint32_t physical(const obs_segment_t *s, uint32_t ordinal) {
    return s->frame.record_count == obs.slots ? obs_index(s, ordinal) : ordinal;
}

bool kova_obs_reader_record(const kova_obs_reader_t *r, size_t i, uint32_t ordinal,
                            kova_obs_record_t *out) {
    const kova_obs_header_v3_t *f = kova_obs_reader_frame(r, i);
    if (!f || !out || ordinal >= f->record_count) return false;
    obs_segment_t *s = r->dir->items[i];
    *out = s->records[physical(s, ordinal)];
    return true;
}

bool obs_pending(void) { return atomic_load(&ctrl.state) != OBS_IDLE; }

int obs_request(uint32_t kind, uint64_t task, const char *path, kova_obs_capture_ticket_t *out) {
    if (!obs_enter()) return KOVA_OBS_CLOSED;
    uint32_t idle = OBS_IDLE;
    if (!atomic_compare_exchange_strong(&ctrl.state, &idle, OBS_RESERVED)) {
        atomic_fetch_add(&ctrl.coalesced, 1);
        obs_leave();
        return KOVA_OBS_BUSY;
    }
    uint64_t e = atomic_fetch_add(&next_capture, 1) + 1;
    ctrl.ticket = (kova_obs_capture_ticket_t){e, kova_obs_mono_ns(), task, kind, KOVA_OBS_OK};
    if (out) *out = ctrl.ticket;
    ctrl.output[0] = 0;
    if (path) strcpy(ctrl.output, path);
    atomic_store(&ctrl.state, OBS_REQUESTED);
    atomic_store_explicit(&ctrl.request, e, memory_order_release);
    kova_obs_rotate_if_requested();
    obs_leave();
    return KOVA_OBS_OK;
}

int kova_obs_request_capture(uint32_t kind, uint64_t task, kova_obs_capture_ticket_t *out) {
    return obs_request(kind, task, NULL, out);
}

int kova_obs_capture_status(uint64_t e, kova_obs_capture_result_t *out) {
    if (!obs_enter()) return KOVA_OBS_CLOSED;
    int rc = KOVA_OBS_BUSY;
    if (!atomic_exchange(&ctrl.result_busy, true)) {
        kova_obs_capture_result_t result = ctrl.results[e % 64];
        if (e && result.capture_epoch == e) {
            if (out) *out = result;
            rc = result.status;
        } else if (!e || e != atomic_load(&ctrl.request)) rc = KOVA_OBS_STALE;
        atomic_store(&ctrl.result_busy, false);
    }
    obs_leave();
    return rc;
}

int kova_obs_wait_persisted(uint64_t e, uint64_t end, kova_obs_capture_result_t *out) {
    int rc;
    while ((rc = kova_obs_capture_status(e, out)) == KOVA_OBS_BUSY && kova_obs_mono_ns() < end)
        obs_sleep();
    return rc;
}

static void complete(kova_obs_capture_result_t result) {
    while (atomic_exchange(&ctrl.result_busy, true)) obs_sleep();
    ctrl.results[result.capture_epoch % 64] = result;
    atomic_store(&ctrl.state, OBS_IDLE);
    atomic_store(&ctrl.result_busy, false);
}

// Only the collector changes a sealed segment. Entries are ordered by
// producer then generation. Keep the cut and its prefix until pinned.
static bool publish(uint64_t cut) {
    uint64_t floor = UINT64_MAX;
    for (uint32_t i = 0; i <= obs.readers; ++i) {
        uint64_t e = atomic_load(&ctrl.readers[i].announced);
        if (e && e < floor) floor = e;
    }
    obs_directory_t *old = atomic_load(&ctrl.directory), *next = NULL;
    for (uint32_t i = 0; i < obs.readers + 3; ++i) {
        obs_directory_t *d = ctrl.dirs + i;
        if (d != old && d->retired < floor) { next = d; break; }
    }
    if (!next) return false;
    next->count = 0;
    for (uint32_t i = 0; i < obs.workers; ++i) {
        obs_writer_t *w = obs.writers + i;
        uint32_t begin = next->count;
        for (uint32_t j = 0; j < obs.depth; ++j) {
            obs_segment_t *s = w->segments[j];
            uint32_t state = atomic_load(&s->state);
            if (state == OBS_SEG_RETIRED && s->retire_epoch < floor)
                atomic_store_explicit(&s->state, OBS_SEG_FREE, memory_order_release);
            if (state == OBS_SEG_SEALED) {
                if (!atomic_compare_exchange_strong(&s->state, &state, OBS_SEG_HELD)) continue;
            } else if (state != OBS_SEG_HELD) continue;
            uint32_t k = next->count++;
            while (k > begin && next->items[k-1]->frame.segment_gen > s->frame.segment_gen) {
                next->items[k] = next->items[k-1];
                --k;
            }
            next->items[k] = s;
        }
        uint32_t keep = obs.depth > 4 ? 3 : 2;
        if (!cut && next->count - begin > keep) {
            memmove(next->items + begin, next->items + next->count - keep, keep * sizeof(*next->items));
            next->count = begin + keep;
        }
    }
    if (next->count == old->count &&
        !memcmp(next->items, old->items, old->count * sizeof(*old->items))) return true;
    atomic_exchange(&ctrl.directory, next);
    uint64_t epoch = atomic_fetch_add(&ctrl.epoch, 1);
    old->retired = epoch;
    // Include frames acquired and evicted in this same scan.
    uint32_t at = 0;
    for (uint32_t i = 0; i < obs.workers; ++i) {
        obs_writer_t *w = obs.writers + i;
        uint32_t start = at;
        while (at < next->count && next->items[at]->frame.base.worker_id == w->header.worker_id) ++at;
        for (uint32_t j = 0; j < obs.depth; ++j) {
            obs_segment_t *s = w->segments[j];
            if (atomic_load(&s->state) != OBS_SEG_HELD) continue;
            uint32_t k = start;
            while (k < at && next->items[k] != s) ++k;
            if (k == at) {
                s->retire_epoch = epoch;
                atomic_store(&s->state, OBS_SEG_RETIRED);
            }
        }
    }
    return true;
}

static void collect(void) {
    if (atomic_load(&ctrl.state) == OBS_REQUESTED &&
        atomic_load(&ctrl.request) == ctrl.ticket.capture_epoch)
        atomic_store(&ctrl.state, OBS_COLLECTING);
    if (atomic_load(&ctrl.state) != OBS_COLLECTING) {
        publish(0);
        return;
    }
    uint64_t e = ctrl.ticket.capture_epoch;
    uint64_t end = ctrl.ticket.requested_mono_ns + 10000000;
    if (kova_obs_mono_ns() < end) {
        for (uint32_t i = 0; i < obs.workers; ++i) {
            obs_writer_t *w = obs.writers + i;
            if (atomic_load(&w->ack) != e && atomic_load(&w->failed) != e) {
                publish(e);
                return;
            }
        }
    }
    publish(e);
    obs_directory_t *d = atomic_load(&ctrl.directory);
    kova_obs_capture_result_t r = {.capture_epoch=e, .expected=obs.expected};
    ctrl.first_cut = UINT64_MAX;
    ctrl.last_cut = 0;
    for (uint32_t i = 0, start = 0; i < d->count; ++i) {
        obs_segment_t *s = d->items[i];
        kova_obs_header_v3_t *f = &s->frame;
        if (i && d->items[i-1]->frame.base.worker_id != f->base.worker_id) start = i;
        if (f->capture_epoch != e || f->seal_mono_ns > end) continue;
        ++r.participating;
        if (f->seal_mono_ns < ctrl.first_cut) ctrl.first_cut = f->seal_mono_ns;
        if (f->seal_mono_ns > ctrl.last_cut) ctrl.last_cut = f->seal_mono_ns;
        uint64_t retained = 0;
        for (uint32_t j = start; j <= i; ++j) retained += d->items[j]->frame.record_count;
        r.retained += retained;
        r.overwritten += f->base.next_seq - retained;
        r.admission_lost += s->admission_loss;
    }
    r.status = r.participating == r.expected ? KOVA_OBS_OK : KOVA_OBS_PARTIAL;
    complete(r);
}

THREAD(collector_main) {
    (void)arg;
    while (!atomic_load(&ctrl.stopping) || obs_pending()) {
        collect();
        obs_sleep();
    }
    return 0;
}

bool obs_start(void) {
    ctrl = (obs_control_t){0};
    size_t count = obs.workers * obs.depth;
    obs_segment_t **entries = calloc((obs.readers + 3) * count, sizeof(*entries));
    if (!entries) return false;
    for (uint32_t i = 0; i < obs.readers + 3; ++i)
        ctrl.dirs[i].items = entries + i * count;
    atomic_store(&ctrl.epoch, 1);
    atomic_store(&ctrl.directory, ctrl.dirs);
    if (start_thread(&collector, collector_main)) return true;
    free(entries);
    return false;
}

void obs_stop(void) {
    atomic_store(&ctrl.stopping, true);
    join_thread(collector);
    free(ctrl.dirs[0].items);
}
