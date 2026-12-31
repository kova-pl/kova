#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#include <unistd.h>
#include <errno.h>
#else
#include <io.h>
#include <sys/stat.h>
#endif
#include <fcntl.h>
#include <stdio.h>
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
static thread_t collector, persistence;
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
    if (path && strlen(path) >= sizeof(ctrl.output)) return KOVA_OBS_IO_ERROR;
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
    ctrl.untimed_retries = 0;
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
    while ((rc = kova_obs_capture_status(e, out)) == KOVA_OBS_BUSY) {
        uint64_t now = kova_obs_mono_ns();
        if (!now || now >= end) break;
        obs_sleep();
    }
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
        if (!cut && atomic_load(&ctrl.state) != OBS_REQUESTED && next->count - begin > keep) {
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
        while (at < next->count && next->items[at]->writer_index == i) ++at;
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
    uint64_t now = kova_obs_mono_ns();
    bool timed = now && ctrl.ticket.requested_mono_ns;
    if (timed ? now < end : ctrl.untimed_retries++ < 10) {
        for (uint32_t i = 0; i < obs.workers; ++i) {
            obs_writer_t *w = obs.writers + i;
            if (atomic_load(&w->owner) && atomic_load(&w->ack) != e && atomic_load(&w->failed) != e) {
                publish(e);
                return;
            }
        }
    }
    publish(e);
    obs_directory_t *d = atomic_load(&ctrl.directory);
    kova_obs_capture_result_t r = {.capture_epoch=e};
    ctrl.first_cut = UINT64_MAX;
    ctrl.last_cut = ctrl.frame_count = ctrl.registered = 0;
    uint32_t at = 0;
    for (uint32_t i = 0; i < obs.expected; ++i) {
        obs_writer_t *w = i < obs.workers ? obs.writers + i : NULL;
        uint32_t gen = w ? atomic_load(&w->generation) : 0;
        if (!gen && obs.legacy) continue;
        uint32_t id = gen ? w->header.worker_id : i;
        obs_coverage_row_t *row = ctrl.rows + r.expected++;
        *row = (obs_coverage_row_t){{id, gen, obs.incarnation}, UINT64_MAX, UINT64_MAX,
                                   gen ? KOVA_OBS_PARTIAL : KOVA_OBS_NO_BUDGET, 1};
        if (!gen) continue;
        ++ctrl.registered;
        if (atomic_load(&w->failed) == e) row->status = KOVA_OBS_NO_SPARE;
        uint32_t start = at, stop = at;
        while (at < d->count && d->items[at]->writer_index == i) {
            const obs_segment_t *s = d->items[at++];
            const kova_obs_header_v3_t *f = &s->frame;
            // Only a final seal proves quiescence at the request boundary.
            bool historical = s->final_cut && f->binding_gen == gen && f->seal_mono_ns &&
                              f->seal_mono_ns <= ctrl.ticket.requested_mono_ns;
            if (f->seal_mono_ns <= end && (f->capture_epoch == e || historical)) stop = at;
        }
        if (stop == start || row->status == KOVA_OBS_NO_SPARE) continue;
        obs_segment_t *last = d->items[stop-1];
        const kova_obs_header_v3_t *f = &last->frame;
        ++r.participating;
        if (f->seal_mono_ns < ctrl.first_cut) ctrl.first_cut = f->seal_mono_ns;
        if (f->seal_mono_ns > ctrl.last_cut) ctrl.last_cut = f->seal_mono_ns;
        row->first_seq = d->items[start]->frame.retained.first_seq;
        row->end_seq = f->base.next_seq;
        row->producer.binding_gen = f->binding_gen;
        row->status = 0x30000; // both endpoints valid
        uint64_t retained = 0;
        for (uint32_t j = start; j < stop; ++j) {
            ctrl.frames[ctrl.frame_count++] = d->items[j];
            retained += d->items[j]->frame.record_count;
        }
        r.retained += retained;
        r.overwritten += f->base.next_seq - retained;
        r.admission_lost += last->admission_loss;
    }
    r.status = timed && r.participating == r.expected ? KOVA_OBS_OK : KOVA_OBS_PARTIAL;
    ctrl.samples = obs.samples;
    memcpy(ctrl.history, obs.history, sizeof(ctrl.history));
    ctrl.pending = r;
    // The collector is the sole publisher. This reserved reader cannot
    // race publication or exhaust the user-facing reader registry.
    pin(&ctrl.readers[obs.readers]);
    atomic_store(&ctrl.state, OBS_PERSISTING);
}

THREAD(collector_main) {
    (void)arg;
    while (!atomic_load(&ctrl.stopping) || obs_pending()) {
        obs_clock_update();
        collect();
        obs_sleep();
    }
    return 0;
}

#define OBS_FILE_LIMIT (512u * 1024u * 1024u)
#define OBS_ENTRY_LIMIT 65536u
#define OBS_BUFFER (1024u * 1024u)

static uint32_t crc(uint32_t sum, const void *ptr, size_t n) {
    const unsigned char *p = ptr;
    sum = ~sum;
    for (size_t i = 0; i < n; ++i) {
        sum ^= p[i];
        for (unsigned bit = 0; bit < 8; ++bit)
            sum = (sum >> 1) ^ ((sum & 1) ? 0xedb88320u : 0);
    }
    return ~sum;
}

typedef struct {
    FILE *file;
    kova_obs_bundle_entry_t *entries, *current;
    uint64_t offset;
} bundle_t;

static void section(bundle_t *b, uint16_t type, uint32_t worker, uint32_t generation) {
    b->current = b->entries++;
    *b->current = (kova_obs_bundle_entry_t){type,0,worker,generation,0,b->offset,0};
}

static bool put(bundle_t *b, const void *data, size_t len) {
    if (len > OBS_FILE_LIMIT - b->offset || fwrite(data, 1, len, b->file) != len) return false;
    b->offset += len;
    b->current->length += len;
    b->current->crc32 = crc(b->current->crc32, data, len);
    return true;
}

static bool frame(bundle_t *b, const obs_segment_t *s) {
    kova_obs_header_v3_t h = s->frame;
    h.capture_epoch = ctrl.ticket.capture_epoch;
    // A standalone frame has room for only one calibration. Do not
    // advertise a seal-time mapping across an unresolved wall step.
    if (ctrl.samples && ctrl.history[0].discontinuity_gen ==
                        ctrl.history[ctrl.samples-1].discontinuity_gen) {
        for (uint32_t i = 0; i < ctrl.samples; ++i)
            if (ctrl.history[i].anchor_mono_ns <= h.seal_mono_ns) h.clock = ctrl.history[i];
    }
    h.header_crc32 = crc(0, &h, sizeof(h));
    section(b, 1, h.base.worker_id, h.binding_gen);
    if (!put(b, &h, sizeof(h))) return false;
    uint32_t first = physical(s, 0);
    const void *data[] = {s->records, s->ids, s->ext};
    const size_t width[] = {32,64,80};
    for (unsigned j = 0; j < 3; ++j) {
        if (!put(b, (const uint8_t *)data[j] + first * width[j], (h.record_count-first)*width[j]) ||
            !put(b, data[j], first * width[j])) return false;
    }
    return true;
}

static int compare_frames(const void *a, const void *b) {
    const obs_segment_t *x = *(obs_segment_t *const *)a, *y = *(obs_segment_t *const *)b;
    if (x->frame.base.worker_id != y->frame.base.worker_id)
        return x->frame.base.worker_id < y->frame.base.worker_id ? -1 : 1;
    return (x->frame.segment_gen > y->frame.segment_gen) - (x->frame.segment_gen < y->frame.segment_gen);
}

static bool write_bundle(FILE *file) {
    if (obs.legacy) qsort(ctrl.frames, ctrl.frame_count, sizeof(*ctrl.frames), compare_frames);
    kova_obs_capture_result_t r = ctrl.pending;
    bool fatal = atomic_load(&ctrl.fatal_state) == 2;
    uint32_t n = ctrl.frame_count + 3 + fatal;
    if (n > OBS_ENTRY_LIMIT) return false;
    kova_obs_bundle_header_t h = {.magic="KBND", .major=1, .flags=(uint16_t)r.status,
        .capture_epoch=r.capture_epoch, .entry_count=n, .entry_bytes=32,
        .trigger_task_id=ctrl.ticket.trigger_task_id, .trigger_kind=ctrl.ticket.trigger_kind};
    memcpy(h.run_id, obs.writers[0].header.run_id, 16);
    bundle_t b = {file,ctrl.entries,NULL,64 + 32*n};
    if (fseek(file, (long)b.offset, SEEK_SET)) return false;
    for (uint32_t j = 0; j < ctrl.frame_count; ++j)
        if (!frame(&b, ctrl.frames[j])) return false;
    obs_coverage_header_t cov = {.magic="COV3", .version=1, .header_bytes=96,
        .capture_epoch=r.capture_epoch, .expected=r.expected, .registered=ctrl.registered,
        .participating=r.participating, .producer_rows=r.expected,
        .retained_ranges=ctrl.frame_count, .unknown_ranges=r.expected-r.participating,
        .overwrite_loss=r.overwritten, .admission_loss=r.admission_lost,
        .known_mask=1, .incomplete_mask=(r.status || r.overwritten || r.admission_lost) ? 1 : 0};
    section(&b, 2, 0, 0);
    if (!put(&b, &cov, sizeof(cov)) || !put(&b, ctrl.rows, sizeof(*ctrl.rows)*r.expected)) return false;
    for (uint32_t j = 0; j < ctrl.frame_count; ++j) {
        const kova_obs_header_v3_t *f = &ctrl.frames[j]->frame;
        obs_coverage_row_t row = {{f->base.worker_id,f->binding_gen,obs.incarnation},
                                 f->retained.first_seq,f->base.next_seq,0x30000,1};
        if (!put(&b, &row, sizeof(row))) return false;
    }
    for (uint32_t j = 0; j < r.expected; ++j)
        if (ctrl.rows[j].status != 0x30000 && !put(&b, ctrl.rows+j, sizeof(*ctrl.rows))) return false;
    section(&b, 3, 0, 0);
    if (!put(&b, ctrl.history, (ctrl.samples ? ctrl.samples : 1) * sizeof(*ctrl.history))) return false;
    section(&b, 8, 0, 0);
    uint64_t meta[] = {ctrl.ticket.requested_mono_ns, ctrl.first_cut, ctrl.last_cut, obs.incarnation};
    if (!put(&b, meta, sizeof(meta))) return false;
    if (fatal) {
        section(&b, 7, 0, 0);
        if (!put(&b, &ctrl.fatal, sizeof(ctrl.fatal))) return false;
    }
    h.file_bytes = b.offset;
    h.header_crc32 = crc(0, &h, sizeof(h));
    return !fseek(file, 0, SEEK_SET) && fwrite(&h, sizeof(h), 1, file) == 1 &&
           fwrite(ctrl.entries, 32, n, file) == n && !fflush(file);
}

static bool persist(void) {
    const char *path = ctrl.output[0] ? ctrl.output : obs.path;
    char tmp[4200];
    snprintf(tmp, sizeof(tmp), "%s.tmp.%llu", path, (unsigned long long)ctrl.ticket.capture_epoch);
#ifdef _WIN32
    int fd = _open(tmp, _O_WRONLY|_O_CREAT|_O_EXCL|_O_BINARY, _S_IREAD|_S_IWRITE);
    if (fd < 0) return false;
    FILE *file = _fdopen(fd, "wb");
    if (!file) { _close(fd); remove(tmp); return false; }
#else
    int fd = open(tmp, O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC, 0600);
    if (fd < 0) return false;
    FILE *file = fdopen(fd, "wb");
    if (!file) { close(fd); remove(tmp); return false; }
#endif
    setvbuf(file, ctrl.buffer, _IOFBF, OBS_BUFFER);
    bool ok = write_bundle(file);
    if (ctrl.before_flush) ctrl.before_flush();
#ifdef _WIN32
    ok = ok && FlushFileBuffers((HANDLE)_get_osfhandle(fd));
#else
    ok = ok && !fsync(fd);
#endif
    uint64_t now = kova_obs_mono_ns();
    if (fclose(file) || (now && ctrl.ticket.requested_mono_ns &&
        now - ctrl.ticket.requested_mono_ns > 2000000000)) ok = false;
#ifdef _WIN32
    ok = ok && MoveFileExA(tmp, path, MOVEFILE_REPLACE_EXISTING|MOVEFILE_WRITE_THROUGH);
#else
    ok = ok && !rename(tmp, path);
    if (ok) {
        strcpy(tmp, path);
        char *slash = strrchr(tmp, '/');
        if (slash) slash[slash == tmp] = 0;
        int dir = open(slash ? tmp : ".", O_RDONLY|O_DIRECTORY|O_CLOEXEC);
        if (dir < 0) return false;
        ok = !fsync(dir) || errno == EINVAL || errno == ENOTSUP;
        close(dir);
        return ok;
    }
#endif
    if (!ok) remove(tmp);
    return ok;
}

THREAD(persistence_main) {
    (void)arg;
    while (!atomic_load(&ctrl.collector_done)) {
        if (atomic_load(&ctrl.state) == OBS_PERSISTING) {
            kova_obs_capture_result_t result = ctrl.pending;
            if (!persist()) {
                result.status = KOVA_OBS_IO_ERROR;
                ++result.persistence_errors;
            } else atomic_store(&ctrl.durable, result.capture_epoch);
            atomic_store(&ctrl.readers[obs.readers].announced, 0);
            complete(result);
        }
        obs_sleep();
    }
    return 0;
}

static void dispose(void) {
    free(ctrl.dirs[0].items);
    free(ctrl.frames);
    free(ctrl.rows);
    free(ctrl.entries);
    free(ctrl.buffer);
}

bool obs_start(void) {
    ctrl = (obs_control_t){0};
    size_t count = obs.workers * obs.depth;
    obs_segment_t **entries = calloc((obs.readers + 3) * count, sizeof(*entries));
    if (!entries) return false;
    for (uint32_t i = 0; i < obs.readers + 3; ++i)
        ctrl.dirs[i].items = entries + i * count;
    ctrl.frames = calloc(count, sizeof(*ctrl.frames));
    ctrl.rows = calloc(obs.expected, sizeof(*ctrl.rows));
    ctrl.entries = calloc(OBS_ENTRY_LIMIT, sizeof(*ctrl.entries));
    ctrl.buffer = malloc(OBS_BUFFER);
    atomic_store(&ctrl.epoch, 1);
    atomic_store(&ctrl.directory, ctrl.dirs);
    if (ctrl.frames && ctrl.rows && ctrl.entries && ctrl.buffer &&
        start_thread(&persistence, persistence_main)) {
        if (start_thread(&collector, collector_main)) return true;
        atomic_store(&ctrl.collector_done, true);
        join_thread(persistence);
    }
    dispose();
    return false;
}

void obs_stop(void) {
    atomic_store(&ctrl.stopping, true);
    join_thread(collector);
    atomic_store(&ctrl.collector_done, true);
    join_thread(persistence);
    dispose();
}

// Validate the directory and every section before exposing selected records.
// Auxiliary storage is bounded independently of the file's advertised size.
static bool validate_bundle(FILE *file, kova_obs_bundle_header_t *h,
                            kova_obs_bundle_entry_t **entries) {
    if (fseek(file, 0, SEEK_END)) return false;
    long bytes = ftell(file);
    if (bytes < 64 || bytes > OBS_FILE_LIMIT || fseek(file, 0, SEEK_SET) ||
        fread(h, 64, 1, file) != 1) return false;
    uint32_t sum = h->header_crc32;
    h->header_crc32 = 0;
    if (memcmp(h->magic, "KBND", 4) || h->major != 1 || h->file_bytes != (uint64_t)bytes ||
        h->entry_bytes != 32 || !h->entry_count || h->entry_count > OBS_ENTRY_LIMIT ||
        64 + h->entry_count*32 > h->file_bytes || sum != crc(0, h, 64)) return false;
    *entries = calloc(h->entry_count, 32);
    if (!*entries || fread(*entries, 32, h->entry_count, file) != h->entry_count) return false;
    uint64_t end = 64 + h->entry_count*32;
    kova_obs_header_v3_t first = {0}, last = {0};
    bool coverage = false;
    for (uint32_t i = 0; i < h->entry_count; ++i) {
        kova_obs_bundle_entry_t *e = *entries + i;
        if (!e->type || e->type > 8 || e->offset % 8 || e->offset < end || !e->length ||
            e->offset > h->file_bytes || e->length > h->file_bytes - e->offset ||
            fseek(file, (long)e->offset, SEEK_SET)) return false;
        end = e->offset + e->length;
        if (e->type == 1) {
            kova_obs_header_v3_t f;
            if (e->length < 256 || fread(&f, 256, 1, file) != 1) return false;
            sum = f.header_crc32;
            f.header_crc32 = 0;
            if (sum != crc(0,&f,256) || memcmp(f.base.magic,"KOBS",4) ||
                f.base.abi_major != 3 || f.base.abi_minor || f.base.registry_version != 3 ||
                f.base.slot_bytes != 32 || f.base.header_bytes != 256 ||
                f.base.ticks_per_second != 1000000000 || f.base.build_id_len > 32 ||
                f.base.slot_count < 256 || f.base.slot_count > 16384 ||
                f.record_count > f.base.slot_count || f.record_count != f.identity_count ||
                f.record_count != f.extension_count || e->length != 256 + 176*f.record_count ||
                f.base.next_seq < f.record_count || f.retained.first_seq != f.base.next_seq - f.record_count ||
                f.segment_begin_seq > f.retained.first_seq || f.base.worker_id != e->worker_id ||
                !f.segment_gen || !f.binding_gen || f.binding_gen != e->binding_gen ||
                f.capture_epoch != h->capture_epoch || memcmp(h->run_id, f.base.run_id, 16)) return false;
            if (!first.segment_gen) first = f;
            if (f.process_incarnation != first.process_incarnation || f.base.machine != first.base.machine ||
                memcmp(f.base.build_id, first.base.build_id, 32) ||
                f.base.build_id_kind != first.base.build_id_kind || f.base.build_id_len != first.base.build_id_len)
                return false;
            if (last.segment_gen && last.base.worker_id == f.base.worker_id) {
                if (last.segment_gen >= f.segment_gen || last.base.next_seq > f.retained.first_seq ||
                    last.binding_gen > f.binding_gen) return false;
            } else if (last.segment_gen && last.base.worker_id > f.base.worker_id) return false;
            last = f;
        } else if (e->type == 2) {
            obs_coverage_header_t c;
            if (coverage || e->length < 96 || fread(&c,96,1,file) != 1 ||
                memcmp(c.magic,"COV3",4) || c.header_bytes != 96 || c.version != 1 ||
                c.capture_epoch != h->capture_epoch || c.participating > c.registered ||
                c.registered > c.expected || c.expected != c.producer_rows ||
                e->length != 96 + 40*((uint64_t)c.producer_rows + c.retained_ranges + c.unknown_ranges))
                return false;
            coverage = true;
        } else if (e->type == 3 && (e->length % 32 || e->length > 64 * 32)) return false;
        if (fseek(file, (long)e->offset, SEEK_SET)) return false;
        uint8_t buf[8192];
        sum = 0;
        for (uint64_t left = e->length; left;) {
            size_t n = left > sizeof(buf) ? sizeof(buf) : (size_t)left;
            if (fread(buf,1,n,file) != n) return false;
            sum = crc(sum,buf,n);
            left -= n;
        }
        if (sum != e->crc32) return false;
    }
    return coverage && end == h->file_bytes;
}

bool kova_obs_bundle_read_frame(const char *path, uint32_t worker, uint64_t segment_gen,
                                kova_obs_header_v3_t *header, kova_obs_record_t *slots, size_t capacity) {
    if (!path || !header || (!slots && capacity)) return false;
    FILE *file = fopen(path, "rb");
    if (!file) return false;
    kova_obs_bundle_header_t h;
    kova_obs_bundle_entry_t *entries = NULL;
    bool ok = false;
    if (validate_bundle(file, &h, &entries)) {
        for (uint32_t i = 0; i < h.entry_count; ++i) {
            const kova_obs_bundle_entry_t *e = entries+i;
            if (e->type != 1 || e->worker_id != worker) continue;
            kova_obs_header_v3_t f;
            if (fseek(file, (long)e->offset, SEEK_SET) || fread(&f, sizeof(f), 1, file) != 1) break;
            if (f.segment_gen != segment_gen) continue;
            if (slots && (f.record_count > capacity ||
                fread(slots, sizeof(*slots), f.record_count, file) != f.record_count)) break;
            *header = f;
            ok = true;
            break;
        }
    }
    free(entries);
    fclose(file);
    return ok;
}

static bool read_worker(const char *path, uint32_t worker, bool single, kova_obs_decoded_snapshot_t *out) {
    if (!path || !out || (out->capacity && !out->slots)) return false;
    FILE *file = fopen(path,"rb");
    if (!file) return false;
    kova_obs_bundle_header_t h;
    kova_obs_bundle_entry_t *entries = NULL;
    bool ok = false;
    obs_snapshot_t snap = {.out=out};
    out->count = 0;
    if (!validate_bundle(file, &h, &entries)) goto done;
    if (single) {
        bool found = false;
        for (uint32_t i = 0; i < h.entry_count; ++i) {
            if (entries[i].type != 1) continue;
            if (found && worker != entries[i].worker_id) goto done;
            worker = entries[i].worker_id;
            found = true;
        }
    }
    for (uint32_t i = 0; i < h.entry_count; ++i) {
        kova_obs_bundle_entry_t *e = entries+i;
        if (e->type != 1) continue;
        if (e->worker_id != worker) continue;
        kova_obs_header_v3_t f;
        if (fseek(file,(long)e->offset,SEEK_SET) || fread(&f,256,1,file) != 1) {
            ok = false;
            break;
        }
        out->header = f.base;
        ok = true;
        if (!out->capacity) continue;
        for (uint32_t j = 0; j < f.record_count;) {
            kova_obs_record_t records[128];
            obs_identity_v3_t ids[128];
            uint32_t n = f.record_count - j;
            if (n > 128) n = 128;
            long start = (long)e->offset + 256;
            if (fseek(file, start + 32*j, SEEK_SET) || fread(records, 32, n, file) != n ||
                fseek(file, start + 32*f.record_count + 64*j, SEEK_SET) || fread(ids, 64, n, file) != n) {
                ok = false;
                goto done;
            }
            for (uint32_t k = 0; k < n; ++k)
                obs_snapshot_append(&snap, &f, j+k, records[k], &ids[k]);
            j += n;
        }
    }
    if (ok) obs_snapshot_finish(&snap);
done:
    free(entries);
    fclose(file);
    return ok;
}

bool obs_bundle_decode_single(const char *path, kova_obs_decoded_snapshot_t *out) {
    return read_worker(path, 0, true, out);
}

bool kova_obs_bundle_read_worker(const char *path, uint32_t worker, kova_obs_decoded_snapshot_t *out) {
    return read_worker(path, worker, false, out);
}
