#include <stdio.h>
#include "keel/runtime/rt_types.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

_Static_assert(sizeof(keel_str_t) == 24, "keel_str_t must be exactly 24 bytes");

typedef struct {
    _Atomic uint64_t refcount;
    size_t len;
    uint8_t bytes[];
} keel_arc_buf_t;

bool keel_utf8_validate(const uint8_t* s, size_t len) {
    size_t i = 0;
    while (i < len) {
        uint8_t c = s[i];
        if (c <= 0x7F) {
            i += 1;
        } else if ((c & 0xE0) == 0xC0) {
            if (i + 1 >= len || (s[i + 1] & 0xC0) != 0x80 || c < 0xC2) return false;
            i += 2;
        } else if ((c & 0xF0) == 0xE0) {
            if (i + 2 >= len || (s[i + 1] & 0xC0) != 0x80 || (s[i + 2] & 0xC0) != 0x80) return false;
            i += 3;
        } else if ((c & 0xF8) == 0xF0) {
            if (i + 3 >= len || c > 0xF4 || (s[i + 1] & 0xC0) != 0x80 ||
                (s[i + 2] & 0xC0) != 0x80 || (s[i + 3] & 0xC0) != 0x80) return false;
            i += 4;
        } else {
            return false;
        }
    }
    return true;
}

static bool is_utf8_boundary(const uint8_t* data, size_t len, size_t idx) {
    if (idx == 0 || idx == len) return true;
    if (idx > len) return false;
    return (data[idx] & 0xC0) != 0x80;
}

keel_str_t keel_str_from_utf8(const uint8_t* data, size_t len, bool* ok) {
    keel_str_t out;
    memset(&out, 0, sizeof(out));
    if (!keel_utf8_validate(data, len)) {
        if (ok) *ok = false;
        return out;
    }
    if (ok) *ok = true;
    if (len <= 22) {
        if (len > 0) memcpy(out.u.sso.buf, data, len);
        out.u.sso.meta = (uint8_t)len;
        return out;
    }
    keel_arc_buf_t* arc = (keel_arc_buf_t*)malloc(sizeof(keel_arc_buf_t) + len + 1);
    if (!arc) { if (ok) *ok = false; return out; }
    atomic_init(&arc->refcount, 1);
    arc->len = len;
    memcpy(arc->bytes, data, len);
    arc->bytes[len] = '\0';
    out.u.arc.ptr = arc->bytes;
    out.u.arc.arc_owner = arc;
    out.u.arc.len = (uint32_t)len;
    out.u.arc.meta = 0x80;
    return out;
}

keel_str_t keel_str_retain(keel_str_t s) {
    if (s.u.sso.meta & 0x80) {
        keel_arc_buf_t* arc = (keel_arc_buf_t*)s.u.arc.arc_owner;
        if (arc) atomic_fetch_add(&arc->refcount, 1);
    }
    return s;
}

void keel_str_release(keel_str_t s) {
    if (s.u.sso.meta & 0x80) {
        keel_arc_buf_t* arc = (keel_arc_buf_t*)s.u.arc.arc_owner;
        if (arc && atomic_fetch_sub(&arc->refcount, 1) == 1) {
            free(arc);
        }
    }
}

size_t keel_str_len(keel_str_t s) {
    return (s.u.sso.meta & 0x80) ? (size_t)s.u.arc.len : (size_t)(s.u.sso.meta & 0x7F);
}

const uint8_t* keel_str_data(const keel_str_t* s) {
    return (s->u.sso.meta & 0x80) ? s->u.arc.ptr : s->u.sso.buf;
}

keel_str_t keel_str_slice(keel_str_t s, size_t start, size_t end, bool* ok) {
    size_t len = keel_str_len(s);
    const uint8_t* ptr = keel_str_data(&s);
    if (start > end || end > len || !is_utf8_boundary(ptr, len, start) || !is_utf8_boundary(ptr, len, end)) {
        if (ok) *ok = false;
        keel_str_t empty;
        memset(&empty, 0, sizeof(empty));
        return empty;
    }
    if (ok) *ok = true;
    size_t sub_len = end - start;
    if (!(s.u.sso.meta & 0x80) || sub_len <= 22) {
        return keel_str_from_utf8(ptr + start, sub_len, ok);
    }
    // O(1) zero-copy ARC slice
    keel_str_t out = keel_str_retain(s);
    out.u.arc.ptr = ptr + start;
    out.u.arc.len = (uint32_t)sub_len;
    return out;
}

bool keel_str_eq(keel_str_t a, keel_str_t b) {
    size_t la = keel_str_len(a), lb = keel_str_len(b);
    if (la != lb) return false;
    return la == 0 || memcmp(keel_str_data(&a), keel_str_data(&b), la) == 0;
}

void keel_vec_i64_init(keel_vec_i64_t* v) { memset(v, 0, sizeof(*v)); }
void keel_vec_i64_free(keel_vec_i64_t* v) { free(v->data); memset(v, 0, sizeof(*v)); }

bool keel_vec_i64_try_reserve(keel_vec_i64_t* v, size_t extra) {
    if (v->iter_borrows > 0) return false;
    size_t need = v->len + extra;
    if (need <= v->cap) return true;
    size_t new_cap = v->cap ? v->cap * 2 : 8;
    while (new_cap < need) new_cap *= 2;
    int64_t* next = (int64_t*)realloc(v->data, new_cap * sizeof(int64_t));
    if (!next) return false;
    v->data = next;
    v->cap = new_cap;
    return true;
}

bool keel_vec_i64_push(keel_vec_i64_t* v, int64_t val) {
    if (v->iter_borrows > 0) return false;  // Prevent mutation during active iteration!
    if (!keel_vec_i64_try_reserve(v, 1)) return false;
    v->data[v->len++] = val;
    return true;
}

void keel_vec_i64_iter_begin(keel_vec_i64_t* v) { ++v->iter_borrows; }
void keel_vec_i64_iter_end(keel_vec_i64_t* v) { if (v->iter_borrows > 0) --v->iter_borrows; }

#if defined(_MSC_VER) && !defined(__clang__)
#define KEEL_THREAD_LOCAL __declspec(thread)
#else
#define KEEL_THREAD_LOCAL _Thread_local
#endif

#define KEEL_COPY_MAX_VISITED 256
static KEEL_THREAD_LOCAL const void* g_copy_visited[KEEL_COPY_MAX_VISITED];
static KEEL_THREAD_LOCAL size_t g_copy_depth = 0;

bool keel_copy_visit_enter(const void* ptr) {
    for (size_t i = 0; i < g_copy_depth; ++i) {
        if (g_copy_visited[i] == ptr) return false;  // Cycle detected!
    }
    if (g_copy_depth >= KEEL_COPY_MAX_VISITED) return false;
    g_copy_visited[g_copy_depth++] = ptr;
    return true;
}

void keel_copy_visit_leave(const void* ptr) {
    if (g_copy_depth > 0 && g_copy_visited[g_copy_depth - 1] == ptr) {
        --g_copy_depth;
    }
}

static uint64_t keel_hash_i64(int64_t key, uint64_t seed) {
    uint64_t x = (uint64_t)key ^ seed;
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return x;
}

void keel_map_i64_init(keel_map_i64_t* m, uint64_t rng_seed) {
    memset(m, 0, sizeof(*m));
    m->seed = rng_seed ? rng_seed : 0x9e3779b97f4a7c15ULL;
}

void keel_map_i64_free(keel_map_i64_t* m) {
    free(m->keys);
    free(m->vals);
    free(m->states);
    memset(m, 0, sizeof(*m));
}

static bool keel_map_i64_rehash(keel_map_i64_t* m, size_t new_cap) {
    int64_t* nk = (int64_t*)calloc(new_cap, sizeof(int64_t));
    int64_t* nv = (int64_t*)calloc(new_cap, sizeof(int64_t));
    uint8_t* ns = (uint8_t*)calloc(new_cap, sizeof(uint8_t));
    if (!nk || !nv || !ns) { free(nk); free(nv); free(ns); return false; }
    size_t mask = new_cap - 1;
    for (size_t i = 0; i < m->cap; ++i) {
        if (m->states[i] == 1) {
            size_t idx = (size_t)(keel_hash_i64(m->keys[i], m->seed) & mask);
            while (ns[idx] == 1) idx = (idx + 1) & mask;
            nk[idx] = m->keys[i];
            nv[idx] = m->vals[i];
            ns[idx] = 1;
        }
    }
    free(m->keys); free(m->vals); free(m->states);
    m->keys = nk; m->vals = nv; m->states = ns; m->cap = new_cap;
    return true;
}

bool keel_map_i64_put(keel_map_i64_t* m, int64_t key, int64_t val) {
    if (m->iter_borrows > 0) return false;
    if (m->cap == 0 || (m->len + 1) * 10 >= m->cap * 7) {
        size_t next = m->cap == 0 ? 16 : m->cap * 2;
        if (!keel_map_i64_rehash(m, next)) return false;
    }
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    size_t first_tomb = (size_t)-1;
    for (;;) {
        if (m->states[idx] == 0) {
            size_t dst = (first_tomb != (size_t)-1) ? first_tomb : idx;
            m->keys[dst] = key;
            m->vals[dst] = val;
            m->states[dst] = 1;
            m->len++;
            return true;
        }
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            m->vals[idx] = val;
            return true;
        }
        if (m->states[idx] == 2 && first_tomb == (size_t)-1) first_tomb = idx;
        idx = (idx + 1) & mask;
    }
}

bool keel_map_i64_get(const keel_map_i64_t* m, int64_t key, int64_t* out) {
    if (m->cap == 0) return false;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (m->states[idx] == 0) return false;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            if (out) *out = m->vals[idx];
            return true;
        }
        idx = (idx + 1) & mask;
    }
    return false;
}

bool keel_map_i64_remove(keel_map_i64_t* m, int64_t key) {
    if (m->iter_borrows > 0 || m->cap == 0) return false;
    size_t mask = m->cap - 1;
    size_t idx = (size_t)(keel_hash_i64(key, m->seed) & mask);
    for (size_t probe = 0; probe < m->cap; ++probe) {
        if (m->states[idx] == 0) return false;
        if (m->states[idx] == 1 && m->keys[idx] == key) {
            m->states[idx] = 2;
            m->len--;
            return true;
        }
        idx = (idx + 1) & mask;
    }
    return false;
}

void keel_set_i64_init(keel_set_i64_t* s, uint64_t rng_seed) { keel_map_i64_init(&s->inner, rng_seed); }
void keel_set_i64_free(keel_set_i64_t* s) { keel_map_i64_free(&s->inner); }
bool keel_set_i64_insert(keel_set_i64_t* s, int64_t key) { return keel_map_i64_put(&s->inner, key, 1); }
bool keel_set_i64_contains(const keel_set_i64_t* s, int64_t key) { return keel_map_i64_get(&s->inner, key, NULL); }

void keel_fixed_vec_i64_init(keel_fixed_vec_i64_t* v, size_t cap) {
    v->len = 0;
    v->cap = cap <= KEEL_FIXED_VEC_MAX ? cap : KEEL_FIXED_VEC_MAX;
}

bool keel_fixed_vec_i64_try_push(keel_fixed_vec_i64_t* v, int64_t val) {
    if (v->len >= v->cap) return false;
    v->data[v->len++] = val;
    return true;
}

bool keel_fixed_vec_i64_pop(keel_fixed_vec_i64_t* v, int64_t* out) {
    if (v->len == 0) return false;
    int64_t val = v->data[--v->len];
    if (out) *out = val;
    return true;
}

#include "keel/runtime/rt_fs.h"

bool keel_path_has_traversal(keel_path_view_t pv) {
    if (!pv.ptr || pv.len == 0) return false;
    if (pv.ptr[0] == '/') return true;  // Absolute path escapes capability dir
    size_t i = 0;
    while (i < pv.len) {
        size_t start = i;
        while (i < pv.len && pv.ptr[i] != '/') ++i;
        size_t seg_len = i - start;
        if (seg_len == 2 && pv.ptr[start] == '.' && pv.ptr[start + 1] == '.') return true;
        if (i < pv.len && pv.ptr[i] == '/') ++i;
    }
    return false;
}

keel_io_err_t keel_path_validate(keel_path_view_t pv) {
    if (!pv.ptr || pv.len == 0) return KEEL_IO_INVALID_PATH;
    for (size_t i = 0; i < pv.len; ++i) {
        if (pv.ptr[i] == '\0') return KEEL_IO_INVALID_PATH;
    }
    if (!keel_utf8_validate((const uint8_t*)pv.ptr, pv.len)) return KEEL_IO_INVALID_PATH;
    if (keel_path_has_traversal(pv)) return KEEL_IO_PERMISSION_DENIED;
    return KEEL_IO_OK;
}

keel_fs_t keel_fs_read_only(keel_fs_t fs) {
    fs.read_only = true;
    return fs;
}

void keel_memfs_init(keel_memfs_t* mfs) { memset(mfs, 0, sizeof(*mfs)); }

void keel_memfs_destroy(keel_memfs_t* mfs) {
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        free(mfs->files[i].data);
        mfs->files[i].data = NULL;
        mfs->files[i].used = false;
    }
}

static keel_io_err_t memfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            if (mfs->files[i].len > max_bytes) return KEEL_IO_LIMIT_EXCEEDED;
            if (out_buf && mfs->files[i].len > 0) memcpy(out_buf, mfs->files[i].data, mfs->files[i].len);
            if (out_len) *out_len = mfs->files[i].len;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t memfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    if (path.len >= 64) return KEEL_IO_INVALID_PATH;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    keel_memfs_entry_t* slot = NULL;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            slot = &mfs->files[i];
            break;
        }
        if (!mfs->files[i].used && !slot) slot = &mfs->files[i];
    }
    if (!slot) return KEEL_IO_OTHER;
    uint8_t* copy = len > 0 ? (uint8_t*)malloc(len) : NULL;
    if (len > 0 && !copy) return KEEL_IO_OTHER;
    if (len > 0) memcpy(copy, data, len);
    free(slot->data);
    slot->data = copy;
    slot->len = len;
    memcpy(slot->path, path.ptr, path.len);
    slot->path[path.len] = '\0';
    slot->used = true;
    return KEEL_IO_OK;
}

static keel_io_err_t memfs_remove_file(void* ctx, bool read_only, keel_path_view_t path) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_memfs_t* mfs = (keel_memfs_t*)ctx;
    for (size_t i = 0; i < KEEL_MEMFS_MAX_FILES; ++i) {
        if (mfs->files[i].used && strlen(mfs->files[i].path) == path.len &&
            memcmp(mfs->files[i].path, path.ptr, path.len) == 0) {
            free(mfs->files[i].data);
            mfs->files[i].data = NULL;
            mfs->files[i].used = false;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

keel_fs_t keel_memfs_as_fs(keel_memfs_t* mfs) {
    return (keel_fs_t){mfs, false, memfs_read_bounded, memfs_write_atomic, memfs_remove_file};
}

static keel_io_err_t embedfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    const keel_embedfs_t* efs = (const keel_embedfs_t*)ctx;
    for (size_t i = 0; i < efs->count; ++i) {
        if (strlen(efs->entries[i].path) == path.len &&
            memcmp(efs->entries[i].path, path.ptr, path.len) == 0) {
            if (efs->entries[i].len > max_bytes) return KEEL_IO_LIMIT_EXCEEDED;
            if (out_buf && efs->entries[i].len > 0) memcpy(out_buf, efs->entries[i].data, efs->entries[i].len);
            if (out_len) *out_len = efs->entries[i].len;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t embedfs_write_ro(void* ctx, bool ro, keel_path_view_t p, const uint8_t* d, size_t l) {
    (void)ctx; (void)ro; (void)p; (void)d; (void)l;
    return KEEL_IO_READ_ONLY;
}

static keel_io_err_t embedfs_remove_ro(void* ctx, bool ro, keel_path_view_t p) {
    (void)ctx; (void)ro; (void)p;
    return KEEL_IO_READ_ONLY;
}

keel_fs_t keel_embedfs_as_fs(const keel_embedfs_t* efs) {
    return (keel_fs_t){(void*)efs, true, embedfs_read_bounded, embedfs_write_ro, embedfs_remove_ro};
}

static keel_io_err_t simfs_read_bounded(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    char name[32] = {0};
    if (path.len >= sizeof(name)) return KEEL_IO_INVALID_PATH;
    memcpy(name, path.ptr, path.len);
    for (size_t i = 0; i < sfs->storage->file_count; ++i) {
        if ((sfs->storage->files[i].exists_durable || sfs->storage->files[i].exists_pending) &&
            strcmp(sfs->storage->files[i].name, name) == 0) {
            uint8_t page[KEEL_SIM_PAGE_SIZE];
            keel_sim_storage_read_page(sfs->storage, (int)i, 0, page);
            size_t n = max_bytes < KEEL_SIM_PAGE_SIZE ? max_bytes : KEEL_SIM_PAGE_SIZE;
            if (out_buf) memcpy(out_buf, page, n);
            if (out_len) *out_len = n;
            return KEEL_IO_OK;
        }
    }
    return KEEL_IO_NOT_FOUND;
}

static keel_io_err_t simfs_write_atomic(void* ctx, bool read_only, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (read_only) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_simfs_t* sfs = (keel_simfs_t*)ctx;
    char name[32] = {0};
    if (path.len >= sizeof(name) || len > KEEL_SIM_PAGE_SIZE) return KEEL_IO_INVALID_PATH;
    memcpy(name, path.ptr, path.len);
    int fd = keel_sim_storage_create(sfs->storage, name);
    if (fd < 0) return KEEL_IO_OTHER;
    uint8_t page[KEEL_SIM_PAGE_SIZE];
    memset(page, 0, sizeof(page));
    if (len > 0) memcpy(page, data, len);
    keel_sim_storage_write_page(sfs->storage, fd, 0, page);
    // AtomicFile.commit(): sync_data -> sync_dir!
    keel_sim_storage_fsync_file(sfs->storage, fd);
    keel_sim_storage_fsync_dir(sfs->storage);
    return KEEL_IO_OK;
}

static keel_io_err_t simfs_remove(void* ctx, bool read_only, keel_path_view_t path) {
    (void)ctx;
    if (read_only) return KEEL_IO_READ_ONLY;
    return keel_path_validate(path);
}

keel_fs_t keel_simfs_as_fs(keel_simfs_t* sfs) {
    return (keel_fs_t){sfs, false, simfs_read_bounded, simfs_write_atomic, simfs_remove};
}

void keel_mountfs_init(keel_mountfs_t* m) { memset(m, 0, sizeof(*m)); }

bool keel_mountfs_mount(keel_mountfs_t* m, const char* prefix, keel_fs_t target) {
    if (!m || !prefix || m->count >= KEEL_MOUNTFS_MAX) return false;
    strncpy(m->mounts[m->count].prefix, prefix, sizeof(m->mounts[m->count].prefix) - 1);
    m->mounts[m->count].target = target;
    m->count++;
    return true;
}

static bool mountfs_resolve(keel_mountfs_t* m, keel_path_view_t path, keel_fs_t* out_fs, keel_path_view_t* out_rel) {
    for (size_t i = 0; i < m->count; ++i) {
        size_t plen = strlen(m->mounts[i].prefix);
        if (path.len > plen && memcmp(path.ptr, m->mounts[i].prefix, plen) == 0 && path.ptr[plen] == '/') {
            *out_fs = m->mounts[i].target;
            out_rel->ptr = path.ptr + plen + 1;
            out_rel->len = path.len - plen - 1;
            return true;
        }
    }
    return false;
}

static keel_io_err_t mountfs_read(void* ctx, keel_path_view_t path, uint8_t* out_buf, size_t max_bytes, size_t* out_len) {
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.read_bounded(target.ctx, rel, out_buf, max_bytes, out_len);
}

static keel_io_err_t mountfs_write(void* ctx, bool ro, keel_path_view_t path, const uint8_t* data, size_t len) {
    if (ro) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.write_atomic(target.ctx, target.read_only, rel, data, len);
}

static keel_io_err_t mountfs_remove(void* ctx, bool ro, keel_path_view_t path) {
    if (ro) return KEEL_IO_READ_ONLY;
    keel_io_err_t ve = keel_path_validate(path);
    if (ve != KEEL_IO_OK) return ve;
    keel_fs_t target; keel_path_view_t rel;
    if (!mountfs_resolve((keel_mountfs_t*)ctx, path, &target, &rel)) return KEEL_IO_NOT_FOUND;
    return target.remove_file(target.ctx, target.read_only, rel);
}

keel_fs_t keel_mountfs_as_fs(keel_mountfs_t* m) {
    return (keel_fs_t){m, false, mountfs_read, mountfs_write, mountfs_remove};
}

/* Keel FFI-callable std.fs runtime wrappers */
int64_t keel_fs_check_path(const char* path) {
    if (!path) return (int64_t)KEEL_IO_INVALID_PATH;
    keel_path_view_t pv = {path, strlen(path)};
    return (int64_t)keel_path_validate(pv);
}

int64_t keel_fs_mem_new(void) {
    keel_memfs_t* mfs = (keel_memfs_t*)calloc(1, sizeof(keel_memfs_t));
    if (mfs) keel_memfs_init(mfs);
    return (int64_t)(intptr_t)mfs;
}

int64_t keel_fs_mem_write_str(int64_t handle, const char* path, const char* content, int64_t read_only) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs || !path || !content) return (int64_t)KEEL_IO_INVALID_PATH;
    keel_fs_t fs = keel_memfs_as_fs(mfs);
    if (read_only != 0) fs = keel_fs_read_only(fs);
    keel_path_view_t pv = {path, strlen(path)};
    return (int64_t)fs.write_atomic(fs.ctx, fs.read_only, pv, (const uint8_t*)content, strlen(content));
}

int64_t keel_fs_mem_read_len(int64_t handle, const char* path) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs || !path) return -1;
    keel_fs_t fs = keel_memfs_as_fs(mfs);
    keel_path_view_t pv = {path, strlen(path)};
    uint8_t buf[256];
    size_t out_len = 0;
    keel_io_err_t err = fs.read_bounded(fs.ctx, pv, buf, sizeof(buf), &out_len);
    return err == KEEL_IO_OK ? (int64_t)out_len : -(int64_t)err;
}

void keel_fs_mem_free(int64_t handle) {
    keel_memfs_t* mfs = (keel_memfs_t*)(intptr_t)handle;
    if (!mfs) return;
    keel_memfs_destroy(mfs);
    free(mfs);
}

/* Minimal byte/string/buffer primitives for pure-Keel std.json / std.net / std.sql */
int64_t keel_str_byte_len(const char* s) {
    return s ? (int64_t)strlen(s) : 0;
}

int64_t keel_str_byte_at(const char* s, int64_t idx) {
    if (!s || idx < 0) return -1;
    size_t n = strlen(s);
    if ((size_t)idx >= n) return -1;
    return (int64_t)(uint8_t)s[idx];
}

const char* keel_str_slice_cstr(const char* s, int64_t start, int64_t end) {
    if (!s || start < 0 || end < start) return "";
    size_t n = strlen(s);
    if ((size_t)start > n) start = (int64_t)n;
    if ((size_t)end > n) end = (int64_t)n;
    size_t len = (size_t)(end - start);
    char* out = (char*)malloc(len + 1);
    if (!out) return "";
    if (len > 0) memcpy(out, s + start, len);
    out[len] = '\0';
    return out;
}

int64_t keel_str_eq_cstr(const char* a, const char* b) {
    if (!a || !b) return (a == b) ? 1 : 0;
    return strcmp(a, b) == 0 ? 1 : 0;
}

typedef struct {
    char* data;
    size_t len;
    size_t cap;
} keel_c_strbuf_t;

int64_t keel_buf_new(void) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)calloc(1, sizeof(keel_c_strbuf_t));
    if (b) {
        b->cap = 64;
        b->data = (char*)malloc(b->cap);
        if (b->data) b->data[0] = '\0';
    }
    return (int64_t)(intptr_t)b;
}

static void keel_buf_ensure(keel_c_strbuf_t* b, size_t extra) {
    if (b->len + extra + 1 <= b->cap) return;
    size_t nc = b->cap * 2;
    while (nc < b->len + extra + 1) nc *= 2;
    char* nd = (char*)realloc(b->data, nc);
    if (nd) { b->data = nd; b->cap = nc; }
}

void keel_buf_push_byte(int64_t h, int64_t ch) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    keel_buf_ensure(b, 1);
    b->data[b->len++] = (char)(ch & 0xFF);
    b->data[b->len] = '\0';
}

void keel_buf_push_str(int64_t h, const char* s) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b || !s) return;
    size_t n = strlen(s);
    keel_buf_ensure(b, n);
    memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
}

void keel_buf_push_i64(int64_t h, int64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%lld", (long long)v);
    if (n > 0) keel_buf_push_str(h, tmp);
}

const char* keel_buf_as_str(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    return (b && b->data) ? b->data : "";
}

void keel_buf_free(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(intptr_t)h;
    if (!b) return;
    free(b->data);
    free(b);
}

// ── Bootstrap-friendly handle-based Vec<i64> / Vec<str> & i64-returning buf ops ──

typedef struct {
    int64_t* data;
    size_t len;
    size_t cap;
} keel_c_ivec_t;

typedef struct {
    char** data;
    size_t len;
    size_t cap;
} keel_c_svec_t;

int64_t keel_ivec_new(void) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)calloc(1, sizeof(keel_c_ivec_t));
    return (int64_t)(uintptr_t)v;
}

int64_t keel_ivec_push(int64_t h, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 64;
        int64_t* nd = (int64_t*)realloc(v->data, nc * sizeof(int64_t));
        if (!nd) return -1;
        v->data = nd;
        v->cap = nc;
    }
    v->data[v->len] = val;
    return (int64_t)(v->len++);
}

int64_t keel_ivec_get(int64_t h, int64_t idx) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return 0;
    return v->data[idx];
}

int64_t keel_ivec_set(int64_t h, int64_t idx, int64_t val) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    v->data[idx] = val;
    return 0;
}

int64_t keel_ivec_len(int64_t h) {
    keel_c_ivec_t* v = (keel_c_ivec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_svec_new(void) {
    keel_c_svec_t* v = (keel_c_svec_t*)calloc(1, sizeof(keel_c_svec_t));
    return (int64_t)(uintptr_t)v;
}

int64_t keel_svec_push(int64_t h, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v) return -1;
    if (v->len == v->cap) {
        size_t nc = v->cap ? v->cap * 2 : 64;
        char** nd = (char**)realloc(v->data, nc * sizeof(char*));
        if (!nd) return -1;
        v->data = nd;
        v->cap = nc;
    }
    size_t n = s ? strlen(s) : 0;
    char* copy = (char*)malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    v->data[v->len] = copy;
    return (int64_t)(v->len++);
}

const char* keel_svec_get(int64_t h, int64_t idx) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return "";
    return v->data[idx];
}

int64_t keel_svec_set(int64_t h, int64_t idx, const char* s) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    if (!v || idx < 0 || (size_t)idx >= v->len) return -1;
    free(v->data[idx]);
    size_t n = s ? strlen(s) : 0;
    char* copy = (char*)malloc(n + 1);
    if (!copy) return -1;
    if (n) memcpy(copy, s, n);
    copy[n] = '\0';
    v->data[idx] = copy;
    return 0;
}

int64_t keel_svec_len(int64_t h) {
    keel_c_svec_t* v = (keel_c_svec_t*)(uintptr_t)h;
    return v ? (int64_t)v->len : 0;
}

int64_t keel_buf_push_byte_r(int64_t h, int64_t ch) {
    keel_buf_push_byte(h, ch);
    return 0;
}

int64_t keel_buf_push_str_r(int64_t h, const char* s) {
    keel_buf_push_str(h, s);
    return 0;
}

int64_t keel_buf_push_i64_r(int64_t h, int64_t v) {
    keel_buf_push_i64(h, v);
    return 0;
}

int64_t keel_buf_clear(int64_t h) {
    keel_c_strbuf_t* b = (keel_c_strbuf_t*)(uintptr_t)h;
    if (!b) return -1;
    b->len = 0;
    if (b->data) b->data[0] = '\0';
    return 0;
}
